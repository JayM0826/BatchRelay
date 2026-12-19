"""Command line entry point for the trusted coordinator."""
import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from . import history, metrics
from .checks import run_test
from .codex import Codex, resolve_codex
from .config import min_turns, parse, require
from .engine import Engine
from .github import GitHub
from .graph import schedule, waves
from .state import Journal, home, lock


_SANDBOX_PROBE = """
import os
from pathlib import Path
import tempfile
from uuid import uuid4

scratch = Path(os.environ['TEMP']).resolve()
if scratch.is_relative_to(Path.cwd().resolve()):
    raise RuntimeError('Shared checkout scratch')
with tempfile.TemporaryFile(dir=scratch) as probe:
    probe.write(b'test')
    probe.flush()
try:
    with Path('batchrelay-' + uuid4().hex).open('xb'):
        pass
except PermissionError:
    pass
else:
    raise RuntimeError('Writable checkout')
"""


def _pipeline_preview(plan, batches, through):
    """Show the authorized graph and potential background work, not live admissions."""
    from .pipeline_graph import preview

    policy = plan["pipeline"]
    dependencies, pools = preview(plan, through)
    # Cross-batch edges only point backwards. The authorized prefix is closed
    # under prerequisites, even when the full plan has additional batches.
    graph = {key: refs for key, refs in dependencies.items()
             if int(key.partition(":")[0]) <= through}
    for row in batches:
        row["early_pool"] = [f"{target}:{module['id']}" for target, module in pools[row["batch"]]]
    return {"lookahead": policy["lookahead"], "through": through,
            "early": [key for key in policy["early"] if key in graph],
            "dependencies": graph}


def _preview(plan, explain=False, through=None):
    """Project only IDs and scheduling decisions, never the underlying task text."""
    tasks = plan["tasks"]
    if "pipeline" in plan:
        first = plan["first"]
        if through is None:
            through = first + len(tasks) - 1
        require(type(through) is int and first <= through < first + len(tasks),
                "Outside configured range")
        tasks = tasks[:through - first + 1]
    batches = []
    for n, task in enumerate(tasks, plan["first"]):
        modules = task.get("modules", [])
        deps = schedule(modules) if modules else {}
        batches.append({
            "batch": n,
            "dependencies": deps,
            "waves": waves(deps),
            "weights": {m["id"]: m.get("weight", 1) for m in modules},
            "min_turns": min_turns(task, paos=plan["adapter"] == "paos"),
        })
        if modules and (explain or plan["pool"].get("prioritize") or plan["pool"].get("dynamic")
                        or "contracts" in task
                        or "test_policy" in plan or "context_policy" in plan
                        or any({"acceptance", "kind", "consumes"} & m.keys() for m in modules)):
            from .graph import insights
            batches[-1]["insights"] = insights(task, plan["pool"])
        if "reconcile_policy" in plan:
            batches[-1]["turns_with_reconciliation"] = batches[-1]["min_turns"] + 2
    preview = {"launched": False, "pool": plan.get("pool"), "batches": batches}
    if "pipeline" in plan:
        preview["pipeline"] = _pipeline_preview(plan, batches, through)
    if "recovery_policy" in plan:
        preview["recovery_policy"] = plan["recovery_policy"]
    if "ci_checks" in plan:
        preview["ci_checks"] = len(plan["ci_checks"])
    return preview


def cli(argv=None):
    parser = argparse.ArgumentParser(prog="batchrelay")
    parser.add_argument("command", choices=["plan", "doctor", "status", "run", "recover",
                                             "stop", "clear-stop", "metrics", "history"])
    parser.add_argument("profile", type=Path, help="Absolute or relative trusted plan outside Git")
    parser.add_argument("--through", type=int, help="Last authorized batch, inclusive")
    parser.add_argument("--batch", type=int, help="Metrics for a local batch (default latest)")
    parser.add_argument("--limit", type=int, help="History rows to display (default 30)")
    parser.add_argument("--rebuild", action="store_true", help="Rebuild local reports from journals")
    parser.add_argument("--explain", action="store_true", help="Explain module dependencies and parallelism")
    args = parser.parse_args(argv)
    if args.explain and args.command != "plan":
        parser.error("--explain requires plan")
    if args.batch is not None and (args.command != "metrics" or args.batch < 1):
        parser.error("--batch requires metrics and a positive batch number")
    if (args.limit is not None or args.rebuild) and args.command != "history":
        parser.error("--limit and --rebuild are only available with history")
    if args.limit is not None and not 0 < args.limit < 2**63:
        parser.error("--limit must be positive")
    if args.command in ("metrics", "history") and args.through is not None:
        parser.error("--through does not apply to local reports")
    plan = parse(args.profile)
    if args.command == "plan":
        print(json.dumps(_preview(plan, args.explain, args.through), indent=2))
        return
    repo, first = plan["repo"], plan["first"]
    api = GitHub(repo, plan["branch"], plan["known_prs"])
    root = home() / "runs" / repo.lower()
    if args.command == "metrics":
        numbers = metrics.journal_numbers(root)
        require(numbers and (args.batch is None or args.batch in numbers), "No such local batch")
        summary, _ = metrics.snapshot(Journal(root, args.batch or numbers[-1]))
        print(json.dumps(summary, indent=2, allow_nan=False))
        return
    if args.command == "history":
        if args.rebuild:
            metrics.rebuild(root)
        print(json.dumps(history.rows(root, args.limit or 30), indent=2, allow_nan=False))
        return
    stop = root / "STOP"
    if args.command == "status":
        rows = [Journal(root, int(x.name)).summary() for x in root.glob("*")
                if x.is_dir() and x.name.isdigit()]
        print(json.dumps({"repository": repo, "stop": stop.exists(),
                          "batches": sorted(rows, key=lambda x: x.get("batch", 0))}, indent=2))
        return
    if args.command == "stop":
        root.mkdir(parents=True, exist_ok=True)
        stop.touch()
        print("Stop requested. An in-flight GitHub operation may still finish.")
        return
    if args.command == "clear-stop":
        with lock(root):
            stop.unlink(missing_ok=True)
        print("Stop cleared. No work launched.")
        return
    exe = resolve_codex()
    require(shutil.which("git") and shutil.which("curl"), "Need Git and curl")
    agent = Codex(exe)
    engine = Engine(plan, root, api, agent, exe)
    if args.command == "doctor":
        with lock(root), tempfile.TemporaryDirectory(dir=root) as tmp:
            version = agent.probe()
            base = plan["revision"]
            require(not stop.exists(), "Stop requested")
            require(not (root / str(first)).exists(), "First batch already claimed")
            checkout, _, flows = engine.prepare(Path(tmp) / "src", first, base)
            run_test(exe, checkout.path, ["python", "-I", "-B", "-c", _SANDBOX_PROBE],
                     lambda: None, 60)
            checkout.assert_clean(base)
            print(json.dumps({"repository": repo, "sha": base, "intake": "verified",
                              "ci": flows, "batch": first, "count": len(plan["tasks"]),
                              "test_groups": len(engine.commands(first)),
                              "codex_version": version, "sandbox_probe": "passed", "launched": False}))
    else:
        require(args.through is not None, "Pass --through with the last authorized batch")
        engine.run(args.through, recover=args.command == "recover", preflight=agent.probe)


def main():
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    os.environ["GCM_INTERACTIVE"] = "never"
    try:
        cli()
    except KeyboardInterrupt:
        print("Interrupted. Inspect the durable journal before recovery.", file=sys.stderr)
        return 130
    except RuntimeError as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Stopped: {type(e).__name__}. Check the local plan and state.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
