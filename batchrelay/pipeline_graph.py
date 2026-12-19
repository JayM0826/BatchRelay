"""Cross-batch prerequisites for an explicitly authorized, finite pipeline."""
from .config import require
from .graph import _overlap, _scope, schedule
from .resources import policy as pool_policy


def _references(values, owners):
    require(type(values) is list and all(type(key) is str and key in owners for key in values)
            and len(values) == len(set(values)), "Unknown or repeated pipeline module reference")


def _conflicts(scope, interfaces, previous):
    """Return prior writers, conservatively accounting for batch-wide repairs."""
    for task_scope, writers in previous:
        paths = set()
        matches = []
        for key, owned, locks in writers:
            if _overlap(scope, owned):
                matches.append(key)
                paths.update(path for path in scope if _overlap((path,), owned))
            elif interfaces & locks:
                matches.append(key)
        # An integrator or repair can write in task.allowed outside the union
        # of module grants. With no named owner, wait for the whole prior batch.
        if any(path not in paths and _overlap((path,), task_scope) for path in scope):
            yield from (key for key, _, _ in writers)
        else:
            yield from matches


def dependencies(plan: dict) -> dict[str, tuple[str, ...]]:
    """Validate the policy and combine local schedules with earlier-batch edges.

    A node is identified by its canonical decimal batch number and module ID.
    All new edges point strictly backwards in batch order, so valid local
    schedules remain acyclic. An earlier node completes only at batch acceptance.
    """
    if "pipeline" not in plan:
        return {}
    policy = plan["pipeline"]
    require(type(policy) is dict and not policy.keys() - {"lookahead", "early", "depends_on"},
            "Unsupported pipeline fields")
    require(type(policy.get("lookahead")) is int and 1 <= policy["lookahead"] <= 7,
            "Invalid pipeline.lookahead (integer 1..7)")
    first, tasks = plan["first"], plan["tasks"]
    require(first + len(tasks) - 1 <= 999999, "Invalid pipeline batch number")
    owners, local = {}, {}
    for number, task in enumerate(tasks, first):
        require("modules" in task, "A pipeline requires modular tasks")
        for name, deps in schedule(task["modules"]).items():
            key = f"{number}:{name}"
            owners[key] = number
            local[key] = tuple(f"{number}:{ref}" for ref in deps)

    early = policy.get("early")
    _references(early, owners)
    require(all(owners[key] > first and not local[key] for key in early),
            "Only future local roots can be authorized in pipeline.early")
    explicit = policy.get("depends_on", {})
    require(type(explicit) is dict, "Invalid pipeline.depends_on mapping")
    for key, refs in explicit.items():
        require(key in owners, "Unknown pipeline dependency target")
        _references(refs, owners)
        require(all(owners[ref] < owners[key] for ref in refs),
                "Pipeline dependencies must refer to earlier batches")

    checkpoints = ()
    if plan.get("adapter") == "paos":
        from .paos import CHECKPOINTS
        checkpoints = CHECKPOINTS
    previous, result = [], {}
    for number, task in enumerate(tasks, first):
        writers = []
        for module in task["modules"]:
            key = f"{number}:{module['id']}"
            scope = _scope(module["allowed"])
            locks = {lock.casefold() for lock in module.get("interfaces", ())}
            refs = (*local[key], *explicit.get(key, ()), *_conflicts(scope, locks, previous))
            result[key] = tuple(dict.fromkeys(refs))
            writers.append((key, scope, locks))
        # Compare only against the later module's actual grant. PAOS checkpoint
        # writes are coordinator-only and cannot overlap a valid module grant.
        scope = tuple(_scope((path,))[0] for path in task["allowed"] if path not in checkpoints)
        previous.append((scope, writers))
    return {key: result[key] for key in local}


def _eligible(plan, current, through, deps):
    first, tasks = plan["first"], plan["tasks"]
    # Speculation may never occupy the entire pool. Active weights and the
    # PAOS handover cap are additional runtime constraints.
    cap = pool_policy(plan.get("pool", {}))["max_agents"]
    early = set(plan["pipeline"]["early"])
    last = min(through, current + plan["pipeline"]["lookahead"])
    result = []
    for number in range(current + 1, last + 1):
        for module in tasks[number - first]["modules"]:
            key = f"{number}:{module['id']}"
            if (key in early and module.get("weight", 1) < cap
                    and all(int(ref.partition(":")[0]) < current for ref in deps[key])):
                result.append((number, module))
    return result


def eligible(plan: dict, current: int, through: int) -> list[tuple[int, dict]]:
    """Authorized roots whose prerequisite batches have all merged before current."""
    if "pipeline" not in plan:
        return []
    first = plan["first"]
    require(type(current) is int and type(through) is int
            and first <= current <= through < first + len(plan["tasks"]), "Invalid pipeline range")
    return _eligible(plan, current, through, dependencies(plan))


def preview(plan: dict, through: int) -> tuple[dict, dict]:
    """Compute all preview windows from the same validated graph."""
    if "pipeline" not in plan:
        return {}, {}
    first = plan["first"]
    require(type(through) is int and first <= through < first + len(plan["tasks"]),
            "Invalid pipeline range")
    deps = dependencies(plan)
    return deps, {current: _eligible(plan, current, through, deps)
                  for current in range(first, through + 1)}
