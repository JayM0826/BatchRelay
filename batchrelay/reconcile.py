"""Replay an unpublished candidate on a narrowly authorized documentation advance."""

from hashlib import sha1
import re
import unicodedata

from . import config, paos
from .graph import _overlap, _scope
from .isolation import _delta, _disjoint, _independent
from .vcs import Repo, _ref, _require, _safe_path, _sha


_README = re.compile(r"README(?:\.[a-zA-Z]{2,3}(?:-[a-zA-Z]{2,8})?)?\.md")
_EXTENSIONS = (".md", ".rst", ".png", ".jpg", ".jpeg", ".gif", ".webp",
               ".mp4", ".webm", ".mov")
_CONTROL = re.compile(
    r"(?:agents?|claude|gemini|codex|github|workflows?|scripts?|tools?|tests?|spec|"
    r"management|batches|handover|progress|current|governance|security|contributing|"
    r"code_of_conduct|codeowners|requirements|rules?|policy|policies|architecture|"
    r"adr|wp|pilot|traceability|vision|roadmap|validation|batch_brief)(?:[._-]|$)"
)


def _presentation(name):
    """Directory grants still exclude control files and non-presentation formats."""
    if _README.fullmatch(name):
        return
    parts = unicodedata.normalize("NFKC", name.removesuffix("/")).casefold().split("/")
    _require(name.startswith(("docs/", "assets/", "media/"))
             and (name.endswith("/") or name.casefold().endswith(_EXTENSIONS))
             and not any(p.startswith(".") or _CONTROL.match(p) for p in parts),
             "Upstream change outside permitted documentation and media")


def validate_policy(value) -> dict:
    _require(type(value) is dict and not value.keys() - {"allowed", "max_attempts"},
             "Invalid reconciliation policy")
    attempts = value.get("max_attempts", 1)
    _require(type(attempts) is int and attempts == 1, "Only one reconciliation is supported")
    allowed = value.get("allowed")
    config.paths(allowed)
    _scope(allowed)
    for name in allowed:
        _presentation(name)
    return {"allowed": list(allowed), "max_attempts": 1}


def _granted(name, paths):
    return any(name.startswith(p) if p.endswith("/") else name == p for p in paths)


def _upstream(repo, old, new, allowed, drift_allowed):
    repo._run("merge-base", "--is-ancestor", old, new)
    net = _delta(repo, old, new)
    _require(net, "Empty upstream advance")
    # Also inspect intervening commits and merge edges. A revert must not hide a
    # change to the task's scope or to a launch, review or build control file.
    history = repo._run("log", "--format=", "-m", "--raw", "--no-abbrev", "--no-renames",
                        "--no-ext-diff", "--no-textconv", "-z", old + ".." + new, "--")
    entries = net + history.split("\0")[:-1]
    _require(len(entries) % 2 == 0, "Invalid upstream change")
    names = sorted(set(entries[1::2]))
    _require(not _overlap(_scope(names), _scope(allowed)), "Upstream overlaps task scope")
    for name in names:
        _safe_path(repo.path, name)
        _presentation(name)
        _require(_granted(name, drift_allowed), "Upstream path outside reconciliation policy")
    for row in entries[::2]:
        _require(row.startswith(":") and set(row[1:].split()[:2]) <= {"000000", "100644"},
                 "Only ordinary non-executable upstream files are allowed")
    return names


def _blob(data):
    # Compare exact Git object IDs, including the final newline and original encoding.
    return sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _rewrite(data, batch, branch, base, impl, new_base, new_impl, handover):
    """Change only this batch's anchored SHA pair. Preserve old evidence verbatim."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise RuntimeError("Expected UTF-8 checkpoint records") from None
    prefix = f"Batch {batch} · "
    anchor = prefix + f"`{branch}` · "
    lines = [line for line in text.splitlines() if line.startswith(prefix)]
    _require(len(lines) == 1 and lines[0].startswith(anchor), "Ambiguous PAOS batch anchor")
    pair = re.match(r"`([0-9a-f]{7,40})` (→|->) `([0-9a-f]{7,40})`(?=\s|$)",
                    lines[0][len(anchor):])
    _require(pair and base.startswith(pair[1]) and impl.startswith(pair[3]),
             "PAOS record does not identify the candidate")
    updated = f"`{new_base[:len(pair[1])]}` {pair[2]} `{new_impl[:len(pair[3])]}`"
    text, count = re.subn("^" + re.escape(anchor + pair[0]), anchor + updated, text,
                          flags=re.MULTILINE)
    _require(count == 1, "Unsupported PAOS batch anchor")
    if handover:
        header = f"Baseline / 基线 · `{impl}`"
        _require([s for s in text.splitlines() if s.startswith("Branch / 分支")]
                 == [f"Branch / 分支 · `{branch}`"]
                 and [s for s in text.splitlines() if s.startswith("Baseline / 基线")] == [header]
                 and "BASELINE_SHA" not in text,
                 "PAOS handover baseline mismatch")
        text, count = re.subn("^" + re.escape(header), "Baseline / 基线 · `BASELINE_SHA`",
                              text, flags=re.MULTILINE)
        _require(count == 1, "Ambiguous PAOS handover baseline")
    return text.encode()


def check_anchors(cwd, batch, branch, base, impl) -> None:
    """Prove all three bound records support exact replay, without editing them."""
    _ref(branch)
    _sha(base)
    _sha(impl)
    for name in paos.CHECKPOINTS:
        data = paos._regular(cwd, name).read_bytes()
        note = name == paos.CHECKPOINTS[0]
        checked = _rewrite(data, batch, branch, base, impl, base, impl, note)
        if note:
            checked = checked.replace(b"BASELINE_SHA", impl.encode())
        _require(checked == data, "PAOS checkpoint anchors changed")


def _records(old, fresh, branch, batch, base, impl, head, new_base, new_impl):
    delta = _delta(fresh, impl, head)
    _require(len(delta) == 6 and set(delta[1::2]) == set(paos.CHECKPOINTS),
             "Expected only the three PAOS checkpoint records")
    prepared, expected = {}, {}
    for row, name in zip(delta[::2], delta[1::2]):
        before, after, source, target, change = row[1:].split()
        path = paos._regular(fresh.path, name)
        data = paos._regular(old.path, name).read_bytes()
        _require(change == "M" and before == after == "100644"
                 and _blob(path.read_bytes()) == source and _blob(data) == target,
                 "Unexpected checkpoint type, mode or contents")
        note = name == paos.CHECKPOINTS[0]
        edited = _rewrite(data, batch, branch, base, impl, new_base, new_impl, note)
        prepared[path] = edited
        expected[name] = (source, _blob(edited.replace(b"BASELINE_SHA", new_impl.encode())
                                        if note else edited))
    for path, data in prepared.items():
        path.write_bytes(data)
    paos.checkpoint(fresh.path, batch, branch, new_impl)
    result = fresh.commit(f"Record reconciled handover for PAOS batch {batch}", list(paos.CHECKPOINTS))
    actual = _delta(fresh, new_impl, result)
    _require(len(actual) == 6 and set(actual[1::2]) == set(expected)
             and all(row == ":100644 100644 %s %s M" % expected[name]
                     for row, name in zip(actual[::2], actual[1::2])),
             "Rebuilt checkpoint differs from approved edits")
    return result


def rebuild(old_repo: Repo, fresh_repo: Repo, *, old_base, new_base, head, implementation,
            branch, allowed, drift_allowed, is_paos, title) -> tuple[str, str, list[str]]:
    """Produce a new local candidate. The caller must repeat all delivery gates."""
    old, fresh = old_repo, fresh_repo
    old_path, fresh_path = old.path.resolve(), fresh.path.resolve()
    _require(not old_path.is_relative_to(fresh_path) and not fresh_path.is_relative_to(old_path)
             and old.url == fresh.url and old.base == fresh.branch == fresh.base
             and old.branch == branch and old._config and fresh._config
             and _sha(old_base) != _sha(new_base), "Unexpected reconciliation checkouts")
    _ref(branch)
    config.paths(allowed)
    validate_policy({"allowed": drift_allowed})
    impl = head if implementation is None else _sha(implementation)
    _require((impl != _sha(head)) == is_paos, "Unexpected candidate commit count")
    if is_paos:
        match = re.fullmatch(r"relay/batch-([1-9][0-9]{0,5})-([a-f0-9]{10})", branch)
        _require(match and old_base.startswith(match[2]) and old.base == "main"
                 and all(name in allowed for name in paos.CHECKPOINTS), "Invalid PAOS branch or scope")
        batch = int(match[1])
    for repo, base in ((old, old_base), (fresh, new_base)):
        _independent(repo)
        _require(repo._run("rev-parse", _ref(repo.base), "refs/remotes/origin/" + repo.base)
                 == f"{base}\n{base}", "Pinned main ref changed")
    old._local_feature(head)
    fresh.assert_clean(new_base)
    _require(not fresh._run("for-each-ref", "--format=%(refname)",
                            "refs/remotes/origin/" + branch), "Feature already published")
    upstream = _upstream(fresh, old_base, new_base, allowed, drift_allowed)

    fresh._run("-c", "fetch.fsckObjects=true", "fetch", "--no-tags", "--no-recurse-submodules",
               "--", old_path.as_posix(), _ref(branch))
    parent = impl if is_paos else old_base
    _require(fresh._run("show", "-s", "--format=%H %P", "FETCH_HEAD") == f"{head} {parent}"
             and (not is_paos or fresh._run("show", "-s", "--format=%P", impl) == old_base),
             "Candidate changed or has unexpected parents")
    delta = _delta(fresh, old_base, impl)
    _require(delta and len(delta) % 2 == 0, "Empty or invalid implementation")
    _disjoint(delta[1::2] + upstream)
    if is_paos:
        _require(not _overlap(_scope(delta[1::2]), _scope(paos.CHECKPOINTS)),
                 "Checkpoint changes in implementation")
    for row, name in zip(delta[::2], delta[1::2]):
        _safe_path(old.path, name)
        _safe_path(fresh.path, name)
        _require(_granted(name, allowed) and
                 set(row[1:].split()[:2]) <= {"000000", "100644", "100755"},
                 "Unsafe or out-of-scope implementation")
    fresh._run("diff", "--check", old_base, impl, "--")
    fresh.start(branch)
    fresh._run("read-tree", "-m", "-u", "--aggressive", "--trivial", old_base, new_base, impl)
    tree = _sha(fresh._run("write-tree"))
    _require(_delta(fresh, new_base, tree) == delta, "Rebuilt implementation differs from original")
    new_impl = _sha(fresh._run("commit-tree", tree, "-p", new_base, "-m", title))
    _require(fresh._run("show", "-s", "--format=%P %T", new_impl) == f"{new_base} {tree}",
             "Unexpected rebuilt implementation parent or tree")
    fresh._move_feature(new_base, new_impl)
    result = (_records(old, fresh, branch, batch, old_base, impl, head, new_base, new_impl)
              if is_paos else new_impl)
    old.assert_clean(head)
    fresh.assert_clean(result)
    return new_impl, result, upstream
