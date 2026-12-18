"""Private module clones and deterministic, coordinator-only integration."""

import os
from pathlib import Path
import unicodedata

from .vcs import Repo, _ref, _require, _safe_path, _sha


def _separate(parent: Repo, path: Path) -> None:
    src, dst = parent.path.resolve(), path.resolve()
    _require(not src.is_relative_to(dst) and not dst.is_relative_to(src),
             "Module checkout must be separate from the integrator")
    _require(parent._config and parent.branch != parent.base,
             "Expected a coordinator feature branch")


def _independent(child: Repo) -> None:
    for name in ("commondir", "objects/info/alternates", "info/grafts"):
        _require(not os.path.lexists(child.path / ".git" / name),
                 "Shared or overridden module Git metadata")


def module_repo(parent: Repo, path: Path, name: str, base: str) -> Repo:
    """Clone the pinned local feature, including integrated unpublished waves."""
    _separate(parent, path)
    _ref(name)
    branch = "module/" + name
    _require(branch.casefold() != parent.branch.casefold(), "Duplicate module branch")
    parent.assert_clean(base)
    child = Repo(path, str(parent.path), parent.branch)
    child._clone()  # --no-hardlinks, --no-checkout
    _independent(child)
    _require(child._run("rev-parse", "HEAD") == base, "Module baseline changed")
    child._run("remote", "remove", "origin")
    child._config = (child.path / ".git/config").read_bytes()
    child._run("checkout", "--no-track", "-b", branch, base)
    child.branch, child._head = branch, base
    child.assert_clean(base)
    return child


def _delta(repo: Repo, before: str, after: str) -> list[str]:
    # Full object IDs, both modes and literal paths are part of the comparison.
    return repo._run("diff", "--raw", "--no-abbrev", "--no-renames", "--no-ext-diff",
                     "--no-textconv", "-z", before, after, "--").split("\0")[:-1]


def _disjoint(paths: list[str]) -> None:
    # Sort by component so a file immediately precedes any conflicting descendant.
    keys = sorted(unicodedata.normalize("NFKC", p).casefold().split("/") for p in paths)
    _require(all(b[:len(a)] != a for a, b in zip(keys, keys[1:])),
             "Overlapping module paths")


def integrate(parent: Repo, child: Repo, base: str, head: str, allowed: list[str]) -> str:
    """Replay exactly one scoped change on the coordinator's clean feature tip."""
    _separate(parent, child.path)
    _independent(child)
    _require(child._config and child.base == parent.branch and
             child.url == parent.path.resolve().as_posix() and child.branch.startswith("module/"),
             "Unexpected module origin or branch")
    current = parent._head
    parent.assert_clean(current)
    child.assert_clean(head)
    _require(child._run("rev-parse", _ref(child.base)) == _sha(base),
             "Module baseline ref changed")
    if current != base:
        _require(parent._run("merge-base", base, current) == base,
                 "Module baseline is not an ancestor")

    # Fetch one local ref, without tags, submodules, tracking refs or a merge driver.
    parent._run("-c", "fetch.fsckObjects=true", "fetch", "--no-tags", "--no-recurse-submodules",
                "--", child.path.resolve().as_posix(), _ref(child.branch))
    _require(parent._run("show", "-s", "--format=%H %P", "FETCH_HEAD") == f"{head} {base}",
             "Expected one pinned module commit")
    delta = _delta(parent, base, head)
    _require(delta and len(delta) % 2 == 0, "Empty or invalid module change")
    names = delta[1::2]
    for row, name in zip(delta[::2], names):
        _require(set(row[1:].split()[:2]) <= {"000000", "100644", "100755"},
                 "Module contains a symlink or gitlink")
        _safe_path(child.path, name)
        _safe_path(parent.path, name)
        _require(any(name.startswith(p) if p.endswith("/") else name == p for p in allowed),
                 "Out-of-scope module change")
    _disjoint(names + (parent.paths(base, current) if current != base else []))
    parent._run("diff", "--check", base, head, "--")

    # --aggressive handles deletion against an unchanged file. --trivial refuses
    # any merge that would need to reconcile file contents.
    parent._run("read-tree", "-m", "-u", "--aggressive", "--trivial", base, current, head)
    tree = _sha(parent._run("write-tree"))
    _require(_delta(parent, current, tree) == delta, "Integrated tree differs from module")
    sha = _sha(parent._run("commit-tree", tree, "-p", current, "-m",
                           "Integrate " + child.branch))
    parent._run("update-ref", _ref(parent.branch), sha, current)
    parent._head = sha
    parent.assert_clean(sha)
    return sha
