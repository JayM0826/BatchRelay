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


def parse(path: Path):
    path = path.resolve(strict=True)
    require(not any((p / ".git").exists() for p in path.parents),
            "Keep trusted plans outside all Git checkouts")
    raw = path.read_bytes()
    require(len(raw) <= 100000, "Plan too large")
    p = json.loads(raw.decode("utf-8-sig"))
    fields = {"repo", "branch", "revision", "first", "tasks", "tests", "workflows", "minutes",
              "adapter", "known_prs", "test_seconds", "ci_minutes", "turn_minutes", "feature_ci"}
    require(isinstance(p, dict) and not p.keys() - fields, "Unsupported plan fields")
    require(re.fullmatch("[0-9a-f]{40}", p["revision"]), "Pin the starting main SHA")
    require(type(p["first"]) is int and 1 <= p["first"] <= 999999, "Invalid batch number")
    require(type(p["tasks"]) is list and 1 <= len(p["tasks"]) <= 8, "Authorize 1 to 8 batches")
    for task in p["tasks"]:
        require(set(task) == {"goal", "allowed"} and type(task["goal"]) is str
                and 1 <= len(task["goal"].strip()) <= 3000, "Need one bounded goal per batch")
        paths(task["allowed"])
    adapter = p.setdefault("adapter", "generic")
    require(adapter in ("generic", "paos"), "Unknown adapter")
    require(type(p.setdefault("feature_ci", False)) is bool, "Invalid feature CI flag")
    if adapter == "paos":
        require((p["repo"], p["branch"]) == ("JayM0826/PAOS", "main"), "Wrong PAOS remote")
    require(type(p["workflows"]) is list and p["workflows"]
            and all(re.fullmatch(r"[\w.-]+\.ya?ml", w) for w in p["workflows"]),
            "Required Actions workflow filenames missing")
    require(type(p["tests"]) is list and (p["tests"] or adapter == "paos"), "No test gate")
    for argv in p["tests"]:
        require(type(argv) is list and argv and all(type(s) is str and s and "\0" not in s for s in argv),
                "Provide trusted test argv arrays")
    for name, default, limit in (("minutes", 90, 720), ("ci_minutes", 20, 120),
                                 ("turn_minutes", 35, 240), ("test_seconds", 300, 3600)):
        v = p.setdefault(name, default)
        require(type(v) is int and 1 <= v <= limit, "Invalid timeout")
    p["known_prs"] = {int(k): v for k, v in p.get("known_prs", {}).items()}
    p["digest"] = hashlib.sha256(raw).hexdigest()
    return p
