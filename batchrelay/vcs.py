"""Coordinator-owned Git clones. No shell, shared worktree or overwrite push."""

from copy import copy
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import unicodedata


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _sha(value: str) -> str:
    _require(re.fullmatch("[0-9a-f]{40}", value), "Expected a full Git commit SHA")
    return value


def _ref(branch: str) -> str:
    _require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./-]*", branch)
             and ".." not in branch and branch != "HEAD", "Unsafe branch name")
    return "refs/heads/" + branch


def _plain(path: Path):
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return
    _require(not stat.S_ISLNK(info.st_mode)
             and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
             "Symlink or reparse point in Git checkout")


def _safe_path(root: Path | None, name: str):
    protected = (".git", ".codex", ".env", ".ssh", ".gnupg", ".aws", ".netrc",
                 ".npmrc", ".pypirc", "git~", ".secrets")
    for component in name.split("/"):
        key = unicodedata.normalize("NFKC", component).casefold()
        _require(key and not key.startswith(protected) and not key.endswith((" ", "."))
                 and not re.search(r"[:/\\\x00-\x1f]", key)
                 and not key.endswith((".pem", ".p12", ".key")), "Protected path in batch")
        if root is not None:
            root /= component
            _plain(root)


def _recovery_checkout(root: Path):
    """Do not execute Git in a redirected or partially rewritten checkout."""
    _plain(root)
    _plain(root / ".git")
    _require((root / ".git").is_dir() and (root / ".git/config").is_file(),
             "Expected a private Git directory")
    pending = [root]
    try:
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    # DirEntry.stat reports zero links on Windows. lstat reads
                    # the actual hard-link count without following a symlink.
                    info = os.lstat(entry.path)
                    _require(not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                             "Unexpected reparse point in candidate")
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(entry.path)
                    else:
                        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                                 "Unexpected link or special file in candidate")
    except OSError:
        raise RuntimeError("Cannot verify candidate filesystem") from None
    for name in ("config.worktree", "info/attributes", "shallow", "MERGE_HEAD", "CHERRY_PICK_HEAD",
                 "REVERT_HEAD", "rebase-apply", "rebase-merge", "sequencer", "index.lock"):
        _require(not os.path.lexists(root / ".git" / name), "Unexpected Git recovery state")


class Repo:
    def __init__(self, path: Path, url: str, base_branch: str):
        self.path = Path(path).absolute()
        self.url = str(url)
        self.base = self.branch = base_branch
        self.git = shutil.which("git")
        self._config = None
        self._head = None
        _ref(base_branch)
        _require(self.git, "Git not installed")
        if Path(self.url).is_absolute():
            self.url = Path(self.url).resolve().as_posix()
        else:
            _require(re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+", self.url),
                     "Expected a trusted GitHub HTTPS URL")

    def _run(self, *args: str) -> str:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never",
                   GIT_NO_REPLACE_OBJECTS="1", GIT_LITERAL_PATHSPECS="1")
        if self._config is not None:
            for item in (self.path, self.path / ".git", self.path / ".git/config"):
                _plain(item)
            _require(self._config == (self.path / ".git/config").read_bytes(),
                     "Clone configuration changed")
        command = [self.git, "-c", "core.hooksPath=/dev/null", "-c", "core.eol=lf",
                   "-c", "core.autocrlf=false", "-c", "user.name=BatchRelay",
                   "-c", "user.email=batchrelay@localhost.invalid", *args]
        try:
            res = subprocess.run(command, cwd=self.path.parent if args[0] == "clone" else self.path,
                                 env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, timeout=180)
            _require(res.returncode == 0, f"Git {args[0]} failed (exit {res.returncode})")
            return res.stdout.decode("utf-8").removesuffix("\n")
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            raise RuntimeError(f"Git {args[0]} invocation failed") from None

    def _clone(self):
        _require(self._config is None and not os.path.lexists(self.path),
                 "Refusing to reuse a checkout")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._run("clone", "--no-checkout", "--no-hardlinks", "--branch", self.base,
                  "-c", "core.autocrlf=false", "-c", "core.eol=lf", "--",
                  self.url, str(self.path))
        self._config = (self.path / ".git/config").read_bytes()
        for extra in ((), ("--push",)):
            _require(self._run("remote", "get-url", *extra, "--all", "origin") == self.url,
                     "Unexpected Git remote")

    def clone(self, sha: str) -> None:
        _sha(sha)
        self._clone()
        _require(self._run("rev-parse", "HEAD") == sha, "Remote base changed during clone")
        self._run("checkout", self.base)
        self._head = sha
        self.assert_clean(sha)

    def reopen(self, reference, branch: str, base: str, allowed: list[str]) -> None:
        """Check an uncommitted worker draft against a new trusted clone."""
        reference.assert_clean(base)
        _ref(branch)
        _require(reference.url == self.url and reference.base == self.base and
                 branch != self.base and reference._config and self._config is None,
                 "Invalid draft reference")
        self._config = reference._config
        self._head = base
        self.branch = branch
        for name in self._changes(base):
            _safe_path(self.path, name)
            _require(any(name.startswith(a) if a.endswith("/") else name == a for a in allowed),
                     "Out-of-scope draft")

    def remote_tip(self, branch: str) -> str | None:
        """Resolve one exact head. A transport failure cannot prove absence."""
        ref = _ref(branch)
        _require(self._config and self._head, "Expected a trusted clone")
        self._run("check-ref-format", ref)
        answer = self._run("ls-remote", "--refs", "--heads", "origin", ref)
        if not answer:
            return None
        # ls-remote also matches suffixes. Never infer ownership from such a match.
        sha, _, found = answer.partition("\t")
        _require(found == ref and sha != "0" * 40, "Ambiguous remote branch")
        return _sha(sha)

    def reopen_candidate(self, reference, branch: str, base: str, head: str, allowed: list[str],
                         *, implementation=None, checkpoints=()) -> None:
        """Bind an unpublished, clean candidate after checking it against a fresh base."""
        self._candidate(reference, branch, base, head, allowed, implementation, checkpoints,
                        restore=False)

    def restore_candidate(self, reference, branch: str, base: str, head: str, allowed: list[str],
                          *, implementation=None, checkpoints=()):
        """Rebuild a pinned candidate in reference without touching a partial repair."""
        self._candidate(reference, branch, base, head, allowed, implementation, checkpoints,
                        restore=True)
        reference._run("checkout", "--no-track", "-b", branch, head)
        reference._head, reference.branch = head, branch
        reference.assert_clean(head)
        return reference

    def _candidate(self, reference, branch, base, head, allowed, implementation, checkpoints,
                   *, restore):
        from .config import paths
        from .graph import _overlap, _scope
        from .isolation import _delta, _disjoint, _independent

        paths(allowed)
        ref = _ref(branch)
        here, fresh = self.path.resolve(), reference.path.resolve()
        _require(self._config is None and reference._config and reference.url == self.url
                 and reference.branch == reference.base == self.base
                 and branch.casefold() != self.base.casefold()
                 and not here.is_relative_to(fresh) and not fresh.is_relative_to(here),
                 "Invalid candidate reference")
        impl = _sha(implementation) if implementation is not None else _sha(head)
        _require(_sha(base) != impl and bool(checkpoints) == (impl != _sha(head))
                 and all(name in allowed for name in checkpoints),
                 "Unexpected candidate commit layout")
        _recovery_checkout(self.path)
        # Keep the caller unbound on *any* failure, including a changed local config.
        candidate = copy(self)
        candidate._config = reference._config
        candidate._head, candidate.branch = head, branch
        for repo in (reference, candidate):
            _independent(repo)
            _require(repo._run("rev-parse", _ref(self.base), "refs/remotes/origin/" + self.base)
                     == f"{base}\n{base}", "Pinned main ref changed")
            _require(not repo._run("for-each-ref", "--format=%(refname)",
                                   "refs/remotes/origin/" + branch), "Feature already published")
        reference.assert_clean(base)
        _require(candidate._run("symbolic-ref", "HEAD") == ref, "Candidate branch changed")
        if not restore:
            candidate.assert_clean(head)
        _require(reference.remote_tip(branch) is None, "Feature already published")

        # An interrupted repair may already have moved the local ref. Only the
        # journal-pinned object may cross into the clean checkout in that case.
        # Explicit v2 is necessary for a local, unadvertised pre-repair commit
        # when Git for Windows 2.24 defaults to the older transport.
        reference._run("-c", "protocol.version=2", "-c", "fetch.fsckObjects=true", "fetch", "--no-tags",
                       "--no-recurse-submodules", "--", here.as_posix(), head if restore else ref)
        _require(reference._run("rev-parse", "FETCH_HEAD") == head and
                 reference._run("show", "-s", "--format=%H %P", impl) == f"{impl} {base}",
                 "Candidate changed or has unexpected parents")
        delta = _delta(reference, base, impl)
        _require(delta and len(delta) % 2 == 0, "Empty or invalid implementation")
        names = delta[1::2]
        _disjoint(names)
        _require(not _overlap(_scope(names), _scope(checkpoints)),
                 "Checkpoint changes in implementation")
        for row, name in zip(delta[::2], names):
            _safe_path(self.path, name)
            _require(set(row[1:].split()[:2]) <= {"000000", "100644", "100755"}
                     and any(name.startswith(p) if p.endswith("/") else name == p for p in allowed),
                     "Unsafe or out-of-scope implementation")
        if checkpoints:
            reference._verify_checkpoint(head, impl, checkpoints)
        reference._run("diff", "--check", base, head, "--")
        if not restore:
            candidate.assert_clean(head)
            self._config, self._head, self.branch = candidate._config, head, branch

    def recover(self, branch: str, head: str, *,
                merged: tuple[str, str] | None = None) -> None:
        """Recover the feature, allowing deletion only after a verified merge."""
        _sha(head)
        _ref(branch)
        _require(branch.casefold() != self.base.casefold(), "Expected a feature branch")
        self._clone()
        self._run("check-ref-format", _ref(branch))
        remote_ref = f"refs/remotes/origin/{branch}"
        if merged is None:
            _require(self._run("rev-parse", "--verify", remote_ref) == head,
                     "Remote feature branch changed before recovery")
        else:
            base, sha = merged
            found = self._run("for-each-ref", "--format=%(objectname) %(refname)", remote_ref)
            _require(found in ("", f"{head} {remote_ref}"),
                     "Remote feature branch changed before recovery")
            _require(self._run("rev-parse", _ref(self.base)) == _sha(sha),
                     "Cloned main differs from the API merge result")
            self._verify_merge_tree(sha, _sha(base), head)
        self._run("checkout", "--no-track", "-b", branch, head)
        self._head = head
        self.branch = branch
        self.assert_clean(head)

    def _changes(self, sha: str) -> list[str]:
        flags = self._run("ls-files", "-v", "-z").split("\0")
        _require(all(x.startswith("H ") for x in flags if x), "Untrusted Git index flags")
        rows = self._run("status", "--porcelain=v2", "--branch", "--untracked-files=all",
                         "--ignored=matching", "--no-renames", "-z").split("\0")
        _require(self._head == _sha(sha) and f"# branch.oid {sha}" in rows
                 and f"# branch.head {self.branch}" in rows,
                 "Unexpected checkout branch or commit")
        changes = []
        for row in rows:
            if not row or row.startswith("# "):
                continue
            _require(not row.startswith("! "), "Ignored file or directory in checkout")
            if row.startswith("? "):
                changes.append(row[2:])
            else:
                _require(row.startswith(("1 .M N... ", "1 .D N... ")),
                         "Unexpected staged changes or index conflict")
                changes.append(row.split(" ", 8)[8])
        return changes

    def assert_clean(self, sha: str) -> None:
        _require(not self._changes(sha), "Dirty checkout")

    def start(self, branch: str) -> None:
        _require(self.branch == self.base and branch.casefold() != self.base.casefold(),
                 "Expected a distinct feature branch")
        self.assert_clean(self._head)
        self._run("check-ref-format", _ref(branch))
        self._run("checkout", "-b", branch)
        self.branch = branch
        self.assert_clean(self._head)

    def commit(self, subject: str, allowed: list[str], exclude: tuple[str, ...] = ()) -> str:
        _require(self.branch != self.base, "Cannot commit directly to the base")
        files = []
        for name in self._changes(self._head):
            _safe_path(self.path, name)
            if name in exclude:
                continue
            _require(any(name.startswith(a) if a.endswith("/") else name == a
                         for a in allowed), "Out-of-scope file")
            files.append(name)
        _require(files, "Empty batch commit")
        for i in range(0, len(files), 32):
            self._run("add", "-A", "--", *files[i:i+32])
        raw = self._run("diff", "--cached", "--raw", "--no-renames", "-z").split("\0")[:-1]
        _require(len(raw) == 2 * len(files) and set(raw[1::2]) == set(files),
                 "Staged paths differ from approved paths")
        for row in raw[::2]:
            _require(set(row[1:].split()[:2]) <= {"000000", "100644", "100755"},
                     "Symlinks and gitlinks cannot be committed")
        self._run("diff", "--cached", "--check")
        tree = self._run("write-tree")
        self._run("commit", "--no-gpg-sign", "-m", subject)
        _require(self._run("show", "-s", "--format=%P %T", "HEAD") == f"{self._head} {tree}",
                 "Unexpected commit contents")
        self._head = _sha(self._run("rev-parse", "HEAD"))
        _require(set(self._changes(self._head)) <= set(exclude), "Uncommitted files after commit")
        return self._head

    def _local_feature(self, head: str) -> None:
        _require(self._config and self.branch.casefold() != self.base.casefold(),
                 "Expected a local feature branch")
        self.assert_clean(head)
        _require(not self._run("for-each-ref", "--format=%(refname)",
                               "refs/remotes/origin/" + self.branch),
                 "Cannot rewrite a published feature branch")

    def _move_feature(self, head: str, target: str) -> None:
        self._run("update-ref", "--no-deref", _ref(self.branch), target, head)
        self._head = target
        self.assert_clean(target)

    def squash(self, base: str, head: str, subject: str) -> str:
        """Keep draft commits local. Publishable history has only the pinned parent."""
        self._local_feature(head)
        _require(self._run("rev-parse", _ref(self.base)) == _sha(base),
                 "Aggregate base changed")
        self._run("merge-base", "--is-ancestor", base, head)
        tree = _sha(self._run("rev-parse", head + "^{tree}"))
        _require(tree != self._run("rev-parse", base + "^{tree}"), "Empty aggregate")
        aggregate = _sha(self._run("commit-tree", tree, "-p", base, "-m", subject))
        _require(self._run("show", "-s", "--format=%P %T", aggregate) == f"{base} {tree}",
                 "Unexpected aggregate parent or tree")
        self._move_feature(head, aggregate)
        return aggregate

    def rewind_checkpoint(self, head: str, implementation: str,
                          checkpoints: tuple[str, ...]) -> None:
        """Remove exactly one unpublished handover before revising its implementation."""
        self._local_feature(head)
        self._verify_checkpoint(head, implementation, checkpoints)
        # A two-tree checkout refuses clobbering local edits. Move only the
        # verified feature ref and only if its original tip is still current.
        self._run("read-tree", "-m", "-u", head, implementation)
        self._move_feature(head, implementation)

    def _verify_checkpoint(self, head: str, implementation: str,
                           checkpoints: tuple[str, ...]) -> None:
        _require(self._run("show", "-s", "--format=%P", head) == _sha(implementation),
                 "Unexpected checkpoint parent")
        raw = self._run("diff", "--raw", "--no-renames", "-z",
                        implementation, head, "--").split("\0")[:-1]
        _require(checkpoints and len(raw) == 2 * len(checkpoints)
                 and set(raw[1::2]) == set(checkpoints), "Unexpected checkpoint paths")
        for row, name in zip(raw[::2], raw[1::2]):
            _safe_path(self.path, name)
            old, new, _, _, status = row[1:].split()
            _require(status == "M" and old == new and new in ("100644", "100755"),
                     "Expected regular checkpoint edits")

    def paths(self, base: str, head: str) -> list[str]:
        return self._run("diff", "--name-only", "--no-renames", "-z",
                         _sha(base), _sha(head), "--").split("\0")[:-1]

    def diff(self, base: str, head: str) -> str:
        data = self._run("diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                         "--unified=4", _sha(base), _sha(head), "--")
        _require(data and len(data.encode()) <= 140000 and "Binary files " not in data,
                 "Review requires a bounded, textual diff")
        return data

    def previous(self, sha: str) -> list[str]:
        parents = self._run("show", "-s", "--format=%P", _sha(sha)).split()
        if parents:
            return self.paths(parents[0], sha)
        return self._run("ls-tree", "-rz", "--name-only", sha).split("\0")[:-1]

    def push(self, sha: str) -> None:
        self.assert_clean(sha)
        _require(self.branch != self.base, "Cannot push the base")
        ref = _ref(self.branch)
        result = self._run("push", "--porcelain", "--no-follow-tags",
                           f"--force-with-lease={ref}:", "origin", f"{sha}:{ref}")
        _require(any(line.startswith(f"*\t{sha}:{ref}\t") for line in result.splitlines()),
                 "Feature branch was not newly created")

    def _verify_merge(self, ref: str, base: str, head: str) -> str:
        self.assert_clean(head)
        _require(self.branch != self.base, "Expected a feature branch")
        local_base = self._run("rev-parse", _ref(self.base))
        self._run("fetch", "--no-tags", "--no-recurse-submodules", "origin", ref)
        sha = _sha(self._run("rev-parse", "FETCH_HEAD"))
        # A recovery clone may already contain the completed merge on main.
        _require(local_base == _sha(base) or (ref == _ref(self.base) and local_base == sha),
                 "Merge base changed")
        self._verify_merge_tree(sha, base, head)
        return sha

    def _verify_merge_tree(self, sha: str, base: str, head: str) -> None:
        tree = self._run("rev-parse", head + "^{tree}")
        _require(self._run("show", "-s", "--format=%P %T", sha) == f"{base} {head} {tree}",
                 "Merge parents or tree differ from the tested change")

    def verify_pr(self, n: int, base: str, head: str) -> str:
        _require(type(n) is int and n > 0, "Invalid pull request number")
        return self._verify_merge(f"refs/pull/{n}/merge", base, head)

    def tree(self, head: str) -> str:
        return _sha(self._run("rev-parse", _sha(head) + "^{tree}"))

    def verify_merged(self, sha: str, base: str, head: str) -> None:
        _require(self._verify_merge(_ref(self.base), base, head) == _sha(sha),
                 "Remote main differs from the API merge result")
        self._run("checkout", self.base)
        self._run("merge", "--ff-only", sha)
        self.branch = self.base
        self._head = sha
        self.assert_clean(sha)
