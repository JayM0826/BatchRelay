"""Validate module plans and order writers without introducing dependency cycles."""
import re
import unicodedata

from . import config
from .vcs import _safe_path


_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?")
_INTERFACE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,95}")
_FIELDS = {"id", "goal", "allowed", "depends_on", "interfaces", "weight", "tests"}


def _scope(paths: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    # Include a slash on both file and directory keys to compare whole segments.
    keys = []
    for path in paths:
        name = path.removesuffix("/")
        _safe_path(None, name)
        key = unicodedata.normalize("NFKC", name).casefold()
        config.require(not any(_DEVICE.fullmatch(part) for part in key.split("/")),
                       "Reserved device in module path")
        keys.append(key + "/")
    config.require(len(keys) == len(set(keys)), "Duplicate module path")
    return tuple(keys)


def _overlap(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    return any(p.startswith(right) for p in left) or any(p.startswith(left) for p in right)


def waves(deps: dict[str, tuple[str, ...]]) -> list[list[str]]:
    """Group dependency-ready modules in declaration order before resource limits."""
    config.require(type(deps) is dict, "Invalid dependency map")
    for name, refs in deps.items():
        config.require(type(name) is str and type(refs) in (list, tuple)
                       and all(type(ref) is str and ref in deps for ref in refs),
                       "Unknown or invalid module dependency")
        config.require(len(refs) == len(set(refs)), "Duplicate module dependency")
    pending = deps.copy()
    groups = []
    while pending:
        ready = [key for key, refs in pending.items() if pending.keys().isdisjoint(refs)]
        config.require(ready, "Module dependency cycle")
        groups.append(ready)
        for key in ready:
            del pending[key]
    return groups


def _order(deps: dict[str, tuple[str, ...]]) -> list[str]:
    return [name for group in waves(deps) for name in group]


def schedule(modules: list[dict]) -> dict[str, tuple[str, ...]]:
    """Return prerequisites in integration order. Unrelated modules stay independent."""
    config.require(type(modules) is list and 1 <= len(modules) <= 32,
                   "Expected 1 to 32 modules")
    deps, scopes, interfaces = {}, {}, {}
    for module in modules:
        config.require(type(module) is dict and not module.keys() - _FIELDS,
                       "Unsupported module fields")
        name = module.get("id")
        config.require(type(name) is str and _ID.fullmatch(name) and not _DEVICE.fullmatch(name)
                       and name not in deps, "Invalid or duplicate module id")
        config.paths(module.get("allowed"))
        scopes[name] = _scope(module["allowed"])
        locks = module.get("interfaces", [])
        config.require(type(locks) is list and all(type(i) is str and _INTERFACE.fullmatch(i)
                                                  for i in locks), "Invalid module interface")
        interfaces[name] = {i.casefold() for i in locks}
        config.require(len(interfaces[name]) == len(locks), "Duplicate module interface")
        refs = module.get("depends_on", [])
        config.require(type(refs) is list, "Invalid module dependencies")
        deps[name] = tuple(refs)

    # Only add edges from earlier writers in an already valid topological order.
    result = {}
    for name in _order(deps):
        conflicts = (prior for prior in result if prior not in deps[name]
                     and (interfaces[name] & interfaces[prior]
                          or _overlap(scopes[name], scopes[prior])))
        result[name] = deps[name] + tuple(conflicts)
    # Newly serialized writers can move to a later wave. Keep ancestry replay
    # and coordinator integration in the same order after adding those edges.
    return {name: result[name] for name in _order(result)}


def ancestors(deps: dict[str, tuple[str, ...]], name: str) -> tuple[str, ...]:
    """All prerequisites, once each, in a stable order suitable for replay."""
    order = _order(deps)
    config.require(type(name) is str and name in deps, "Unknown module")
    needed = {name}
    for node in reversed(order):
        if node in needed:
            needed.update(deps[node])
    return tuple(node for node in order if node in needed and node != name)


def validate_task(task: dict, *, paos: bool = False) -> None:
    """Enforce module-specific policy inside the coordinator's authorized task."""
    config.require(type(task) is dict, "Invalid task")
    if "modules" not in task:
        return
    config.paths(task.get("allowed"))
    schedule(task["modules"])
    if paos:
        from .paos import CHECKPOINTS
        reserved = _scope(CHECKPOINTS)
    for module in task["modules"]:
        goal = module.get("goal")
        config.require(type(goal) is str and goal.strip() and len(goal) <= 3000,
                       "Need one bounded goal per module")
        for path in module["allowed"]:
            # Match Repo.commit exactly. Folding is for conflict checks, never grants.
            config.require(any(path.startswith(p) if p.endswith("/") else path == p
                               for p in task["allowed"]), "Module path outside batch scope")
        if paos:
            config.require(not _overlap(_scope(module["allowed"]), reserved),
                           "PAOS checkpoints are reserved for the integrator")
        weight = module.get("weight", 1)
        config.require(type(weight) is int and 1 <= weight <= 8, "Invalid module weight")
        tests = module.get("tests", [])
        config.require(type(tests) is list, "Expected module tests")
        for argv in tests:
            config.require(type(argv) is list and argv and all(type(s) is str and s and "\0" not in s
                                                               for s in argv),
                           "Provide trusted module test argv arrays")
