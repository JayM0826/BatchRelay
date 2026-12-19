"""Private module clones and deterministic, coordinator-only integration."""

from copy import copy
from functools import partial
import os
from pathlib import Path
import unicodedata

from .vcs import Repo, _plain, _recovery_checkout, _ref, _require, _safe_path, _sha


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


def _pinned_reader(repo: Repo) -> Repo:
    # Even a clean git status may refresh the shared index. An optional lock
    # from another clone would make a pipeline checkout look interrupted.
    reader = copy(repo)
    reader._run = partial(repo._run, "--no-optional-locks")
    return reader


def module_repo(parent: Repo, path: Path, name: str, base: str) -> Repo:
    """Clone the pinned local feature, including integrated unpublished waves."""
    _separate(parent, path)
    _ref(name)
    branch = "module/" + name
    _require(branch.casefold() != parent.branch.casefold(), "Duplicate module branch")
    _pinned_reader(parent).assert_clean(base)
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


def stage_dependencies(origin, target, root, dependencies, check):
    """Materialize a private dependency-only baseline, pinning each handoff.

    No worker has run in target yet. Retain the original coordinator as the
    source of every clone, including multi-parent and transitive snapshots.
    """
    # A chain of already-pinned commits needs only one fetch and checkout.
    # At a fan-in the remaining siblings still require exact delta replay.
    end, previous = 0, root
    for _, _, base, tip, _ in dependencies:
        if base != previous:
            break
        previous = tip
        end += 1
    revisions = {}
    if end:
        _stage_chain(origin, target, root, dependencies[:end], check)
        revisions.update((name, tip) for name, _, _, tip, _ in dependencies[:end])
    for name, source, base, tip, allowed in dependencies[end:]:
        check()
        revisions[name] = _replay(target, source, base, tip, allowed, origin, root)
    if revisions:
        target._run("update-ref", _ref(target.base), target._head, root)
    return target._head, revisions


def integrate(parent: Repo, child: Repo, base: str, head: str, allowed: list[str], *,
              root: str | None = None) -> str:
    """Replay exactly one scoped change on the coordinator's clean feature tip."""
    return _replay(parent, child, base, head, allowed, parent, root)


def synchronize(parent: Repo, source: Repo, child: Repo, base: str, head: str,
                allowed: list[str], directory: Path, name: str, check) -> tuple[Repo, str]:
    """Replay an early module in a fresh clone of the admitted batch for retesting."""
    from .config import paths
    from .graph import _DEVICE, _ID, _scope

    check()
    paths(allowed)
    _scope(allowed)
    _require(type(name) is str and _ID.fullmatch(name) and not _DEVICE.fullmatch(name)
             and child.branch == "module/" + name, "Unexpected pipeline module")
    current = parent._head
    for pin in (base, head, current):
        _require(type(pin) is str, "Missing pipeline revision")
        _sha(pin)

    try:
        _require(isinstance(directory, (str, Path)) and ".." not in Path(directory).parts,
                 "Invalid pipeline directory")
        target = Path(directory).absolute() / name
        for path in (*reversed(target.parents), target):
            _plain(path)
        inputs = (parent, source, child)
        for i, repo in enumerate(inputs):
            _separate(repo, target)
            for peer in inputs[:i]:
                _separate(repo, peer.path)
            _recovery_checkout(repo.path)
            _independent(repo)
        source, child = map(_pinned_reader, (source, child))

        def check_snapshot():
            source.assert_clean(base)
            _require(source._run("rev-parse", _ref(source.base)) == base,
                     "Pipeline snapshot baseline changed")

        check_snapshot()
        check()
        fresh = module_repo(parent, target, name, current)
        # Unlike replay inside a dynamic region, the previous batch base
        # must be an ancestor of this exact new tip. Never fetch into parent.
        check()
        tip = _replay(fresh, child, base, head, allowed, source, None)
        check()
        delta = _delta(child, base, head)
        _scope(delta[1::2])
        _require(fresh._run("show", "-s", "--format=%P", tip) == current
                 and _delta(fresh, current, tip) == delta, "Pipeline delta changed")
        check_snapshot()
        _check_source(fresh, child, base, head, source)
        _pinned_reader(parent).assert_clean(current)
        fresh.assert_clean(tip)
        return fresh, tip
    except OSError:
        raise RuntimeError("Cannot verify pipeline checkout") from None


def _check_source(parent, child, base, head, origin):
    _separate(parent, child.path)
    _independent(child)
    _require(child._config and child.base == origin.branch and
             child.url == origin.path.resolve().as_posix() and child.branch.startswith("module/"),
             "Unexpected module origin or branch")
    child.assert_clean(head)
    _require(child._run("rev-parse", _ref(child.base)) == _sha(base),
             "Module baseline ref changed")


def _fetch(parent, child):
    # Fetch one local ref, without tags, submodules, tracking refs or a merge driver.
    parent._run("-c", "fetch.fsckObjects=true", "fetch", "--no-tags", "--no-recurse-submodules",
                "--", child.path.resolve().as_posix(), _ref(child.branch))


def _checked_delta(parent, child, base, head, allowed):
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
    parent._run("diff", "--check", base, head, "--")
    return delta


def _stage_chain(origin, target, root, chain, check):
    target.assert_clean(root)
    for _, source, base, tip, _ in chain:
        check()
        _check_source(target, source, base, tip, origin)
    _fetch(target, chain[-1][1])
    log = target._run("rev-list", "--parents", f"--max-count={len(chain) + 1}",
                      _sha(root) + "..FETCH_HEAD")
    expected = [f"{tip} {base}" for _, _, base, tip, _ in reversed(chain)]
    _require(log.splitlines() == expected, "Expected pinned dependency chain")
    names = []
    for _, source, base, tip, allowed in chain:
        check()
        names.extend(_checked_delta(target, source, base, tip, allowed)[1::2])
    _disjoint(names)
    head = chain[-1][3]
    target._run("read-tree", "-m", "-u", root, head)
    target._run("update-ref", _ref(target.branch), head, root)
    target._head = head
    target.assert_clean(head)


def _replay(parent, child, base, head, allowed, origin, root):
    current = parent._head
    parent.assert_clean(current)
    _check_source(parent, child, base, head, origin)
    if current != base and root is None:
        _require(parent._run("merge-base", base, current) == base,
                 "Module baseline is not an ancestor")
    _fetch(parent, child)
    _require(parent._run("show", "-s", "--format=%H %P", "FETCH_HEAD") == f"{head} {base}",
             "Expected one pinned module commit")
    if root is not None:
        # A dependency-only snapshot omits unrelated work. Its commit may
        # be off the final first-parent chain. Both tips must descend from
        # the pinned region root before the exact blob/mode comparison.
        for revision in {base, current} - {_sha(root)}:
            parent._run("merge-base", "--is-ancestor", root, revision)
    delta = _checked_delta(parent, child, base, head, allowed)
    _disjoint(delta[1::2] + (parent.paths(base, current) if current != base else []))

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
