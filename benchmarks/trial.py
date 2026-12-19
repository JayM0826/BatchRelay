"""Measure the real coordinator through local review. No publication or GitHub calls.

Run from the source root with python -B -m benchmarks.trial --agents 1,2 --modules 2.
Scripted workers and reviewer are the default. Both modes use a local bare origin
and simulate remote CI. --live uses the installed Codex CLI and its test sandbox,
consumes real turns and requires an existing login.
Use --report-dir NEW_ABSOLUTE_DIR to keep the coordinator's reports for every
sample and pool size. No module checkout or private journal is exported.
"""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid

from batchrelay.analysis import concurrency_metrics
from batchrelay.checks import env, run_test
from batchrelay.codex import Codex, resolve_codex
from batchrelay.config import parse, require
from batchrelay.engine import Engine
from batchrelay.metrics import public_version
from batchrelay.resources import policy as pool_policy
from batchrelay.state import Journal


TEST = ["python", "-B", "-m", "unittest", "discover", "-s", "tests"]
CONTEXT = "Use pure Python 3.11. Only int inputs are in scope. No dependencies."
REPORTS = ("events.jsonl", "metrics.json", "timeline.json", "report.html")


def seed(root, count, *, extra_checks=None):
    """Use the same pinned fixture and immutable oracle for every pool size."""
    src, origin = root / "seed", root / "origin.git"
    (src / "tests").mkdir(parents=True)
    # Keep the oracle and worker outputs comparable on Windows and POSIX.
    (src / ".gitattributes").write_bytes(b"*.py text eol=lf\n")
    modules = []
    for i in range(1, count + 1):
        name = f"m{i}"
        goal = (f"Create {name}.py with clamp(value: int) -> int, saturating integers to "
                f"the inclusive range [-{i}, {i}]. Verify only your module with "
                f"{' '.join(TEST)} -p test_{name}.py. Other modules are independent.")
        modules.append({"id": name, "goal": goal, "allowed": [name + ".py"]})
        (src / "tests" / f"test_{name}.py").write_text(
            f"""import unittest
from {name} import clamp


class TestClamp(unittest.TestCase):
    def test_integer_domain(self):
        for value in [-(2**64), *range(-20, 21), 2**64]:
            with self.subTest(value=value):
                result = clamp(value)
                self.assertIs(type(result), int)
                expected = -{i} if value < -{i} else {i} if value > {i} else value
                self.assertEqual(result, expected)
""", encoding="utf-8", newline="\n")

    for i, checks in (extra_checks or {}).items():
        require(type(i) is int and 1 <= i <= count, "Unknown fixture")
        with (src / "tests" / f"test_m{i}.py").open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(checks)

    def git(*args):
        cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false",
               "-c", "user.name=BatchRelay", "-c", "user.email=batchrelay@localhost.invalid"]
        safe = env() | {"GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
                        "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}
        return subprocess.run([*cmd, *args], cwd=src, check=True, timeout=60, env=safe,
                              capture_output=True, text=True).stdout.strip()

    git("init")
    git("symbolic-ref", "HEAD", "refs/heads/main")
    git("add", "--", "tests", ".gitattributes")
    git("commit", "--no-gpg-sign", "-m", "Integer clamp acceptance suite")
    git("clone", "--bare", "--no-hardlinks", ".", str(origin))
    return origin, git("rev-parse", "HEAD"), modules


def policy(root, base, modules, limit, host_limits):
    task = {"goal": "Implement the specified integer clamp modules.", "context": CONTEXT,
            "allowed": [m["allowed"][0] for m in modules], "modules": modules}
    pool = {"max_agents": limit, "max_turns": 64, "max_revisions": 0, **host_limits}
    plan = {"repo": "benchmark/fixture", "branch": "main", "revision": base,
            "first": 1, "tasks": [task], "pool": pool, "tests": [TEST],
            "workflows": ["local.yml"], "minutes": 60, "turn_minutes": 6}
    path = root / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    return parse(path)


class LocalAPI:
    def __init__(self, base):
        self.base = base

    def main(self):
        return self.base

    def blockers(self, *args):
        return []

    def ci(self, *args):
        return True

    def issue(self, title, body):
        return 1


class LocalEngine(Engine):
    def finish_candidate(self, j, repo, job):
        data = j.data
        task = self.p["tasks"][0]
        require(sorted(data["paths"]) == sorted(task["allowed"]), "Missing or extra outputs")
        require(data["passed"] == 1 and data["review"]["verdict"] == "approve"
                and data["review"]["head"] == data["head"], "Unverified local result")
        j.mark("complete", merged=data["head"])


def fixture_test(exe, cwd, argv, check, timeout):
    # Only generated fixture code runs here. Live candidates always use run_test.
    require(argv == TEST, "Unexpected fixture command")
    check()
    subprocess.run([sys.executable, *argv[1:]], cwd=cwd, env=env(), capture_output=True,
                   check=True, timeout=timeout)
    check()


class MeasuredAgent:
    def __init__(self, delegate, delay):
        self.delegate, self.delay = delegate, delay
        self.workers, self.sessions, self.lock = [], set(), threading.Lock()
        self.readonly, self.shared = set(), set()

    def run(self, cwd, prompt, writable, thread_id, on_thread, checkpoint, timeout):
        start = time.perf_counter()
        if writable:
            match = re.search(r"^Module ID: (m[1-8])$", prompt, re.MULTILINE)
            name = match[1] if match else cwd.name
            require(re.fullmatch("m[1-8]", name), "Unexpected module")
        try:
            if self.delegate:
                tid, answer = self.delegate.run(cwd, prompt, writable, thread_id, on_thread,
                                                checkpoint, timeout)
            else:
                tid = thread_id or str(uuid.uuid4())
                on_thread(tid)
                checkpoint()
                if writable:
                    time.sleep(self.delay)
                    checkpoint()
                    i = int(name[1:])
                    (cwd / f"{name}.py").write_text(
                        f"def clamp(value: int) -> int:\n    return max(-{i}, min({i}, value))\n",
                        encoding="utf-8", newline="\n")
                    answer = json.dumps({"status": "ready", "summary": f"Implemented {name}",
                                         "evidence": "Coordinator tests pending",
                                         "risks": "Scripted fixture"})
                elif ticket := re.search(r"^ACK [^\n]+", prompt, re.MULTILINE):
                    answer = ticket[0]
                else:
                    head = re.search(r'"head":"([0-9a-f]{40})"', prompt)[1]
                    answer = json.dumps({"verdict": "approve", "head": head,
                                         "reason": "Scripted review response"})
            with self.lock:
                self.sessions.add(tid)
                if not writable:
                    self.readonly.add(cwd)
                elif CONTEXT in prompt:
                    self.shared.add(name)
            return tid, answer
        finally:
            if writable:
                with self.lock:
                    self.workers.append((start, time.perf_counter(), cwd, name))

    def metrics(self, limit=None):
        intervals = [(a, b, name) for a, b, _, name in self.workers]
        result = concurrency_metrics(intervals, limit if limit is not None else max(1, len(intervals)))
        roots = {w[2] for w in self.workers}
        return {**result,
                "workspaces": len(roots),
                "separate_from_integrator": roots.isdisjoint(self.readonly),
                "shared_context_workers": len(self.shared),
                "sessions": len(self.sessions)}


def trial(root, fixture, limit, args, exe):
    origin, base, modules = fixture
    root.mkdir()
    plan = policy(root, base, modules, limit, args.host_limits)
    agent = MeasuredAgent(Codex(exe) if args.live else None, args.delay)
    engine = LocalEngine(plan, root, LocalAPI(base), agent, exe,
                         test=run_test if args.live else fixture_test)
    engine.url = str(origin)
    engine.trial_mode = "live" if args.live else "scripted"
    engine.codex_version = getattr(args, "codex_version", None)
    error = site = None
    start = time.perf_counter()
    try:
        engine.run(1)
    except Exception as exc:
        # Never persist raw prompts, model messages, Git output or local paths.
        error = type(exc).__name__
        frames = traceback.extract_tb(exc.__traceback__)
        # Only coordinator source locations. Keep paths and exception messages private.
        owned = [f for f in frames if Path(f.filename).parent.name == "batchrelay"
                 and f.name not in ("require", "_require")]
        if owned:
            last = owned[-1]
            site = f"{Path(last.filename).name}:{last.name}:{last.lineno}"
            if last.name == "_run" and re.fullmatch(r"Git [a-z-]+ failed \(exit \d+\)", str(exc)):
                site += " " + str(exc)
    elapsed = time.perf_counter() - start
    data = Journal(root, 1).data
    phases = Counter()
    history = data.get("history", [])
    for (phase, begin), (_, end) in zip(history, history[1:]):
        phases[phase] += end - begin
    metrics = agent.metrics(limit)
    success = (not error and data.get("phase") == "complete" and
               metrics["peak_workers"] <= limit and metrics["sessions"] == len(modules) + 2 and
               metrics["separate_from_integrator"] and
               metrics["shared_context_workers"] == len(modules) and
               metrics["workspaces"] == len(modules) == len(agent.workers) and
               set(metrics["worker_s"]) == {m["id"] for m in modules})
    return {"mode": engine.trial_mode, "agents": limit, "elapsed_s": round(elapsed, 4), **metrics,
            "changed_files": len(data.get("paths", [])), "test_groups": data.get("passed", 0),
            "phase_s": {k: round(v, 4) for k, v in phases.items()},
            "final_phase": data.get("phase"), "ok": success, "error": error,
            "failure_site": site}


def summary(runs, limits):
    result = {}
    for n in limits:
        group = [r for r in runs if r["agents"] == n]
        times = [r["elapsed_s"] for r in group if r["ok"]]
        result[n] = {"completed": len(times), "attempted": len(group),
                     "median_s": statistics.median(times) if times else None}
        for field in ("peak_workers", "avg_workers", "agent_s", "overlap_s", "overlap_ratio", "utilization"):
            values = [r[field] for r in group if r["ok"] and r.get(field) is not None]
            result[n]["median_" + field] = statistics.median(values) if values else None
    baseline = result.get(1, {}).get("median_s")
    for n, row in result.items():
        speedup = baseline / row["median_s"] if baseline and row["median_s"] else None
        row["speedup_vs_1"] = round(speedup, 3) if speedup is not None else None
        row["parallel_efficiency"] = round(speedup / n, 6) if speedup is not None else None
    return result


def _plain(path, directory):
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    valid = (stat.S_ISDIR(info.st_mode) if directory else
             stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    require(valid and not reparse, "Unsafe benchmark report entry")
    return info


def export_reports(root, destination, key):
    """Publish one complete sample. Only coordinator-owned files are eligible."""
    require(re.fullmatch(r"(?:scripted|live)-sample-[0-9]{3}-pool-[1-8]", key),
            "Invalid sample key")
    source = root / "metrics" / "batch-001"
    for folder in (root, source.parent, source, destination):
        _plain(folder, True)
    with tempfile.TemporaryDirectory(dir=destination) as scratch:
        staging = Path(scratch) / key
        staging.mkdir(mode=0o700)
        for filename in REPORTS:
            path = source / filename
            entry = _plain(path, False)
            with path.open("rb") as src, (staging / filename).open("xb") as dst:
                require(os.path.samestat(entry, os.fstat(src.fileno())), "Report changed")
                shutil.copyfileobj(src, dst)
        require(not os.path.lexists(destination / key), "Sample already exists")
        staging.rename(destination / key)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agents", default="1,2")
    parser.add_argument("--modules", type=int, choices=range(1, 9))
    parser.add_argument("--repeat", type=int, choices=range(1, 11), default=1)
    parser.add_argument("--delay", type=float, default=3, help="Scripted seconds per worker")
    parser.add_argument("--live", action="store_true", help="Consume real Codex turns")
    parser.add_argument("--cpu-limit-percent", type=int, help="Live CPU admission threshold")
    parser.add_argument("--memory-per-weight-mib", type=int, help="Live MiB per worker")
    parser.add_argument("--reserve-memory-mib", type=int, help="Live reserve in MiB")
    parser.add_argument("--output", type=Path, help="New JSON report path")
    parser.add_argument("--report-dir", type=Path, metavar="NEW_ABSOLUTE_DIR",
                        help="Save each trial's coordinator reports in a new directory")
    args = parser.parse_args()
    if not re.fullmatch("[1-8](,[1-8])*", args.agents) or not 0 <= args.delay <= 60:
        parser.error("Expected comma-separated pool sizes 1..8 and a delay in [0,60]")
    limits = [int(s) for s in args.agents.split(",")]
    count = args.modules or max(2, max(limits))
    if len(limits) != len(set(limits)) or max(limits) > count:
        parser.error("Pool sizes must be distinct and no greater than the module count")
    if args.output and args.output.exists():
        parser.error("Choose a new output path")
    fields = ("cpu_limit_percent", "memory_per_weight_mib", "reserve_memory_mib")
    overrides = {k: vars(args)[k] for k in fields if vars(args)[k] is not None}
    if not args.live:
        if overrides:
            parser.error("Host admission settings apply only to --live")
        overrides = {"cpu_limit_percent": 0, "memory_per_weight_mib": 0}
    try:
        applied = pool_policy(overrides)
    except RuntimeError as exc:
        parser.error(str(exc))
    args.host_limits = {k: applied[k] for k in fields}
    if args.report_dir:
        if not args.report_dir.is_absolute() or ".." in args.report_dir.parts:
            parser.error("--report-dir must be a new absolute directory")
        if args.output and args.output.resolve() == args.report_dir.resolve():
            parser.error("Choose distinct output and report directory paths")
        try:
            args.report_dir.mkdir(mode=0o700, parents=True)
        except OSError:
            parser.error("--report-dir must be a new writable directory")
    exe = version = None
    if args.live:
        try:
            exe = resolve_codex()
            version = public_version(Codex(exe).probe())
        except RuntimeError as exc:
            parser.error(str(exc))
    args.codex_version = version
    runs = []
    with tempfile.TemporaryDirectory(prefix="relay-trial-") as folder:
        root = Path(folder).resolve()
        fixture = seed(root, count)
        for i in range(args.repeat):
            order = limits if i % 2 == 0 else reversed(limits)
            for n in order:
                print(f"Trial {i + 1}, pool={n}, modules={count}", flush=True)
                current = root / f"{i}-{n}"
                run = trial(current, fixture, n, args, exe)
                run["sample"] = i + 1
                if args.report_dir:
                    key = f"{run['mode']}-sample-{i + 1:03d}-pool-{n}"
                    try:
                        export_reports(current, args.report_dir, key)
                    except (OSError, RuntimeError):
                        run["report_saved"] = False
                        print(f"Could not export reports for {key}", file=sys.stderr)
                    else:
                        run.update(report_key=key, report_saved=True)
                runs.append(run)
    report = {"mode": "live" if args.live else "scripted", "base": fixture[1],
              "modules": count, "worker_delay_s": None if args.live else args.delay,
              "host_limits": args.host_limits,
              "runs": runs, "summary": summary(runs, limits)}
    if args.live:
        report["codex_version"] = version
    output = json.dumps(report, indent=2)
    print(output)
    if args.output:
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(output + "\n")
    return 0 if all(r["ok"] and r.get("report_saved", True) for r in runs) else 1


if __name__ == "__main__":
    sys.exit(main())
