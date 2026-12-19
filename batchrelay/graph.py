"""Validate module plans and order writers without introducing dependency cycles."""
import re
import unicodedata

from . import config
from .resources import policy as pool_policy
from .vcs import _safe_path


_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?")
_INTERFACE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,95}")
_FIELDS = {"id", "goal", "allowed", "depends_on", "interfaces", "weight", "tests",
           "kind", "consumes", "acceptance"}
_KINDS = ("implementation", "tests", "fault", "docs", "integration")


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


def _graph(modules: list[dict]):
    config.require(type(modules) is list and 1 <= len(modules) <= 32,
                   "Expected 1 to 32 modules")
    deps, scopes, interfaces = {}, {}, {}
    for module in modules:
        config.require(type(module) is dict and not module.keys() - _FIELDS,
                       "Unsupported module fields")
        name = module.get("id")
        config.require(type(name) is str and _ID.fullmatch(name) and not _DEVICE.fullmatch(name)
                       and name not in deps, "Invalid or duplicate module id")
        config.require(module.get("kind", "implementation") in _KINDS, "Unknown module kind")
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
    result, conflicts = {}, []
    for name in _order(deps):
        prerequisites = list(deps[name])
        for prior in result:
            paths = _overlap(scopes[name], scopes[prior])
            locks = bool(interfaces[name] & interfaces[prior])
            if paths or locks:
                conflicts.append(dict(before=prior, after=name, paths=paths, interfaces=locks))
                if prior not in prerequisites:
                    prerequisites.append(prior)
        result[name] = tuple(prerequisites)
    # Newly serialized writers can move to a later wave. Keep ancestry replay
    # and coordinator integration in the same order after adding those edges.
    return {name: result[name] for name in _order(result)}, conflicts


def schedule(modules: list[dict]) -> dict[str, tuple[str, ...]]:
    """Return prerequisites in integration order. Contract readers need no locks."""
    return _graph(modules)[0]


def barriers(groups, modules, pool):
    """End a dispatch region at joint checks and before repeated file ownership.

    Indices are one-based graph depths. The final boundary is implicit.
    """
    # Avoid staging a growing prefix when there is no possible overlap.
    # Keep a joint acceptance region intact even on a single lane.
    serial = pool.get("max_agents") == 1 or all(len(group) == 1 for group in groups)
    if not pool.get("dynamic") or (serial and not any(m.get("acceptance") for m in modules.values())):
        return list(range(1, len(groups)))
    result, prior = [], []
    for level, group in enumerate(groups, 1):
        scopes = [_scope(modules[key]["allowed"]) for key in group]
        if any(_overlap(a, b) for a in prior for b in scopes):
            result.append(level - 1)
            prior.clear()
        prior.extend(scopes)
        if level < len(groups) and any(modules[key].get("acceptance") for key in group):
            result.append(level)
            prior.clear()
    return result


def _chains(deps):
    """Longest downstream path per node in a topologically ordered schedule."""
    chains = {}
    for name in reversed(deps):
        tails = (chains[child] for child in deps if name in deps[child])
        chains[name] = [name, *max(tails, key=len, default=[])]
    return chains


def dispatch_order(ready, modules, pool, deps):
    """Prefer early checks and long dependency chains, keeping equal priorities stable."""
    if not pool.get("prioritize", 0):
        return list(ready)
    chains = _chains(deps)
    return sorted(ready, key=lambda name: (
        modules[name].get("kind") not in ("fault", "tests"), -len(chains[name])))


def insights(task: dict, pool: dict) -> dict:
    """Preview static parallelism. Never disclose paths, interface names or contract text."""
    validate_task(task)
    pool = pool_policy(pool)
    deps, conflicts = _graph(task["modules"]) if "modules" in task else ({}, [])
    modules = {m["id"]: m for m in task.get("modules", [])}
    groups = waves(deps)
    chains = _chains(deps)
    chain = max((chains[n] for n in deps), key=len, default=[])
    cap = pool["max_agents"]
    peak = 1  # An overweight job can run alone.
    for group in groups:
        remaining = cap
        for count, weight in enumerate(sorted(modules[n].get("weight", 1) for n in group), 1):
            remaining -= weight
            if remaining < 0:
                break
            peak = max(peak, count)

    advice = []
    if not groups:
        advice.append("Split independent changes into modules with separate writable files.")
    if any(pair["paths"] for pair in conflicts):
        advice.append("Narrow overlapping directory scopes to the individual files each module owns.")
    if any(pair["interfaces"] for pair in conflicts):
        advice.append("Keep one interface writer. Move read-only consumers to a frozen contract.")
    if groups and not any(modules[n].get("kind") in ("tests", "fault") for n in groups[0]):
        advice.append("Start test or fault authors from a frozen contract and defer joint checks to acceptance.")
    if len(chain) > 1:
        advice.append("Check which critical-chain dependencies can use a frozen contract alone.")
    width = max(map(len, groups), default=0)
    if peak < min(width, cap):
        advice.append("Split heavy modules into smaller independent changes before raising the worker limit.")
    dynamic = {}
    if pool.get("dynamic"):
        ends = barriers(groups, modules, pool)
        dynamic.update(dynamic=int(len(groups) > len(ends) + 1), dynamic_barriers=ends)
        advice.append("Wave widths are static. Independent work at different depths may overlap."
                      if dynamic["dynamic"] else "This task retains wave boundaries.")
    return dict(critical_chain=chain, critical_depth=len(chain), conflicts=conflicts, **dynamic,
                max_ready=width, parallel_cap=peak, advice=advice,
                dispatch_order=[dispatch_order(group, modules, pool, deps) for group in groups])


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
    config.require("contracts" not in task or "modules" in task, "Task contracts require modules")
    contracts = task.get("contracts", {})
    config.require(type(contracts) is dict and len(contracts) <= 32, "Invalid task contracts")
    for key, text in contracts.items():
        config.require(type(key) is str and _ID.fullmatch(key) and not _DEVICE.fullmatch(key),
                       "Invalid contract id")
        config.require(type(text) is str and text.strip() and len(text) <= 2000 and "\0" not in text,
                       "Expected a short frozen contract")
    if "modules" not in task:
        return
    config.paths(task.get("allowed"))
    schedule(task["modules"])
    if paos:
        from .paos import CHECKPOINTS
        reserved = _scope(CHECKPOINTS)
    for module in task["modules"]:
        reads = module.get("consumes", [])
        config.require(type(reads) is list and all(type(key) is str and key in contracts for key in reads)
                       and len(reads) == len(set(reads)), "Unknown or duplicate contract reference")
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
        for field in ("tests", "acceptance"):
            commands = module.get(field, [])
            config.require(type(commands) is list, "Expected module checks")
            for argv in commands:
                config.require(type(argv) is list and argv
                               and all(type(s) is str and s and "\0" not in s for s in argv),
                               "Provide trusted module test argv arrays")
