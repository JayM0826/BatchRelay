"""A trusted, finite plan. Prompts and repository files cannot supply policy."""
import hashlib
import json
import re
from pathlib import Path


def require(value, why):
    if not value:
        raise RuntimeError(why)


def paths(values):
    require(type(values) is list and 0 < len(values) <= 80, "Missing allowed paths")
    for item in values:
        require(type(item) is str and re.fullmatch(r"[\w.-][\w./-]*", item)
                and not any(s in ("", ".", "..") for s in item.removesuffix("/").split("/")),
                "Unsafe allowed path")


def min_turns(task, *, paos=False):
    count = len(task.get("modules", ()))
    return (count + 2 + int(paos)) if count else 3


def configured_commands(plan, task):
    """Stable 1-based numbering across validation, the early gate and final review."""
    commands = []
    if plan.get("adapter") == "paos":
        from .paos import TESTS
        commands.extend(TESTS)
    commands.extend(plan["tests"])
    for module in task.get("modules", []):
        for key in ("tests", "acceptance"):
            for argv in module.get(key, []):
                if argv not in commands:
                    commands.append(argv)
    return commands


def parse(path: Path):
    from .graph import validate_task
    from .resources import policy

    path = path.resolve(strict=True)
    require(not any((p / ".git").exists() for p in path.parents),
            "Keep trusted plans outside all Git checkouts")
    raw = path.read_bytes()
    require(len(raw) <= 100000, "Plan too large")
    # Reject ambiguous launch grants even when a later duplicate key would
    # hide an earlier one. Keep existing non-pipeline plans unchanged.
    duplicate = False

    def record(pairs):
        nonlocal duplicate
        obj = dict(pairs)
        duplicate |= len(obj) != len(pairs)
        return obj

    p = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=record)
    fields = {"repo", "branch", "revision", "first", "tasks", "tests", "workflows", "minutes",
              "adapter", "known_prs", "test_seconds", "ci_minutes", "turn_minutes", "feature_ci",
              "pool", "context", "context_policy", "test_policy", "reconcile_policy",
              "recovery_policy", "ci_checks", "pipeline"}
    require(isinstance(p, dict) and not p.keys() - fields, "Unsupported plan fields")
    require(re.fullmatch("[0-9a-f]{40}", p["revision"]), "Pin the starting main SHA")
    require(type(p["first"]) is int and 1 <= p["first"] <= 999999, "Invalid batch number")
    require(type(p["tasks"]) is list and 1 <= len(p["tasks"]) <= 8, "Authorize 1 to 8 batches")
    for task in p["tasks"]:
        require(isinstance(task, dict) and {"goal", "allowed"} <= task.keys()
                and not task.keys() - {"goal", "allowed", "modules", "context", "contracts"}
                and type(task["goal"]) is str
                and 1 <= len(task["goal"].strip()) <= 3000, "Need one bounded goal per batch")
        paths(task["allowed"])
        validate_task(task, paos=p.get("adapter") == "paos")
    for record in [p, *p["tasks"]]:
        require(type(record.get("context", "")) is str and len(record.get("context", "")) <= 8000,
                "Context must be text up to 8000 characters")
    if "pool" in p or any("modules" in task for task in p["tasks"]):
        p["pool"] = policy(p.get("pool", {}))
        for task in p["tasks"]:
            minimum = min_turns(task, paos=p.get("adapter") == "paos")
            require(p["pool"]["max_turns"] >= minimum, "Insufficient budget for development and review")
    adapter = p.setdefault("adapter", "generic")
    require(adapter in ("generic", "paos"), "Unknown adapter")
    require(type(p.setdefault("feature_ci", False)) is bool, "Invalid feature CI flag")
    if adapter == "paos":
        from .paos import CHECKPOINTS

        require((p["repo"], p["branch"]) == ("JayM0826/PAOS", "main"), "Wrong PAOS remote")
        for task in p["tasks"]:
            require(all(name in task["allowed"] for name in CHECKPOINTS),
                    "Each PAOS task must explicitly allow all three checkpoint files")
    if "pipeline" in p:
        from .pipeline_graph import dependencies
        require(not duplicate, "Duplicate key in pipeline plan")
        dependencies(p)
    require(type(p["workflows"]) is list and p["workflows"]
            and all(re.fullmatch(r"[\w.-]+\.ya?ml", w) for w in p["workflows"]),
            "Required Actions workflow filenames missing")
    require(type(p["tests"]) is list and (p["tests"] or adapter == "paos"), "No test gate")
    if "recovery_policy" in p:
        recovery = p["recovery_policy"]
        require(type(recovery) is dict and not recovery.keys() - {"attempts", "restart_unpublished"}
                and type(recovery.get("attempts")) is int and 1 <= recovery["attempts"] <= 3
                and type(recovery.get("restart_unpublished", False)) is bool,
                "Require 1–3 recovery attempts and optional boolean restart_unpublished")
    if "ci_checks" in p:
        require(type(p["ci_checks"]) is list and 1 <= len(p["ci_checks"]) <= 16,
                "Expected 1–16 extra sandbox checks during PR CI")
    for argv in p["tests"] + p.get("ci_checks", []):
        require(type(argv) is list and argv and all(type(s) is str and s and "\0" not in s for s in argv),
                "Provide trusted test argv arrays")
    for name, default, limit in (("minutes", 90, 720), ("ci_minutes", 20, 120),
                                 ("turn_minutes", 35, 240), ("test_seconds", 300, 3600)):
        v = p.setdefault(name, default)
        require(type(v) is int and 1 <= v <= limit, "Invalid timeout")
    if "context_policy" in p:
        from .context import validate_policy
        p["context_policy"] = validate_policy(p["context_policy"])
    if "test_policy" in p:
        from .testgate import validate_groups, validate_policy
        p["test_policy"] = validate_policy(p["test_policy"])
        for task in p["tasks"]:
            validate_groups(p["test_policy"], len(configured_commands(p, task)))
    if "reconcile_policy" in p:
        from .reconcile import validate_policy
        p["reconcile_policy"] = validate_policy(p["reconcile_policy"])
        for task in p["tasks"]:
            # A new acknowledgment and independent review must fit the original ceiling.
            if "pool" in p:
                require(p["pool"]["max_turns"] >= min_turns(task, paos=adapter == "paos") + 2,
                        "Insufficient budget for base reconciliation")
    p["known_prs"] = {int(k): v for k, v in p.get("known_prs", {}).items()}
    p["digest"] = hashlib.sha256(raw).hexdigest()
    return p
