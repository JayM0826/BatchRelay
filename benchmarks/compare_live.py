"""One paired live trial of the eight-module plan. Local Git only, no publication."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from . import compare


def settings(base, candidate, agents):
    plan = compare.plan(base, agents, candidate)
    plan["pool"].update(max_turns=10, cpu_limit_percent=96, memory_per_weight_mib=384,
                        reserve_memory_mib=1024)
    plan["tasks"][0]["context"] += (
        " Use Python 3.11 unittest, standard library only. Each implementation goes in its "
        "own top-level module. Test authors must import clamp from the named module, add a "
        "discoverable unittest.TestCase, and check an integer one above the upper limit. "
        "The implementation may be absent in your private checkout. In that case check test "
        "syntax without imports. Do not write any other files or cache files. The coordinator "
        "runs all tests after integration. No changes to the original test suite.")
    return plan


def measure(root, candidate, agents, exe):
    from batchrelay import __version__
    from batchrelay.checks import run_test
    from batchrelay.codex import Codex
    from batchrelay.config import parse, require
    from batchrelay.engine import Engine
    from batchrelay.metrics import public_version
    from batchrelay.state import Journal
    from benchmarks.trial import LocalAPI, seed

    class Local(Engine):
        def finish_candidate(self, j, repo, job):
            d = j.data
            require(sorted(d["paths"]) == sorted(self.p["tasks"][0]["allowed"])
                    and d["passed"] == 4 and d["review"]["verdict"] == "approve"
                    and d["review"]["head"] == d["head"], "Unverified live output")
            # The local candidate is the terminal revision for this simulated
            # handover, just as in the offline trial. Never publish or merge.
            j.mark("complete", merged=d["head"])

    origin, base, _ = seed(root, 4)
    path = root / "plan.json"
    path.write_text(json.dumps(settings(base, candidate, agents)), encoding="utf-8")
    agent = Codex(exe)
    engine = Local(parse(path), root, LocalAPI(base), agent, exe, test=run_test)
    engine.url, engine.trial_mode = str(origin), "live"
    engine.codex_version = agent.probe()
    start = time.perf_counter()
    failure = None
    try:
        engine.run(1)
    except Exception as error:
        failure = type(error).__name__
    elapsed = time.perf_counter() - start
    state = Journal(root, 1).data
    stats = json.loads((root / "metrics/batch-001/metrics.json").read_text("utf-8"))
    concurrency = stats["concurrency"] or {}
    ok = (not failure and stats["status"] == "complete" and stats["coverage"] == "full"
          and stats["turns"] == stats["sessions"] == 10
          and set(concurrency.get("worker_s", {})) == compare.outputs(False).keys()
          and 1 <= concurrency.get("peak_workers", 0) <= agents)
    return dict(version=__version__, base=base, ok=ok, error=failure, phase=state["phase"],
                coverage=stats["coverage"], scheduling=stats.get("scheduling"),
                elapsed_s=round(elapsed, 4), codex_version=public_version(engine.codex_version),
                **{k: stats[k] for k in ("turns", "sessions", "usage", "quality", "concurrency")},
                **{k: stats[k] for k in ("early_tests", "module_metrics") if k in stats})


def child():
    from batchrelay.codex import resolve_codex

    with tempfile.TemporaryDirectory(prefix="relay-live-pair-") as name:
        result = measure(Path(name).resolve(), **json.load(sys.stdin), exe=resolve_codex())
    print(json.dumps(result, allow_nan=False))


def sample(package, candidate, agents):
    from batchrelay.checks import env
    from batchrelay.codex import resolve_codex

    # Both versions use the reviewed local runner. No user-provided helper scripts.
    (package / "benchmarks/compare_live.py").write_bytes(Path(__file__).read_bytes())
    code = ("import sys; sys.path.insert(0,sys.argv[1]); "
            "from benchmarks.compare_live import child; child()")
    proc = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", code, str(package)],
                          cwd=package, env=env() | {"BATCHRELAY_CODEX": resolve_codex()},
                          input=json.dumps(dict(candidate=candidate, agents=agents)).encode(),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=4200, check=True)
    return json.loads(proc.stdout.splitlines()[-1])


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true", required=True,
                        help="Spend up to 20 real Codex turns with the installed CLI")
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--agents", type=int, choices=range(1, 9), default=8)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output path")
    data = dict(mode="live", agents=args.agents, baseline_revision=compare.REVISION,
                remote_ci="simulated", publication=False, runs=[])
    with tempfile.TemporaryDirectory(prefix="relay-live-packages-") as folder:
        for candidate, source in enumerate((args.baseline, compare.SOURCE)):
            package = Path(folder).resolve() / compare.ARMS[candidate]
            fingerprint = compare.stage(source, package, baseline=not candidate)
            print(f"Live trial {candidate + 1} / 2", flush=True)
            result = sample(package, bool(candidate), args.agents)
            data["runs"].append(dict(package=fingerprint, **result))
            print(result["phase"], result["elapsed_s"], flush=True)
    left, right = data["runs"]
    data["comparable"] = (left["ok"] and right["ok"] and left["base"] == right["base"]
                          and left["codex_version"] is not None
                          and left["codex_version"] == right["codex_version"])
    with args.output.open("x", encoding="utf8") as f:
        json.dump(data, f, indent=2, allow_nan=False)
    return 0 if data["comparable"] else 1


if __name__ == "__main__":
    sys.exit(main())
