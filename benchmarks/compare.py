"""Offline paired v0.3/v0.4 benchmark. Use --baseline with a v0.3.0 checkout or export.

Both engines run in isolated Python interpreters. Local Git, integration and Python
tests are real. Workers, intake, review and remote CI are scripted. No publication.
Changes to both the task graph and the coordinator are part of this comparison.
"""
import argparse
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid


SOURCE = Path(__file__).resolve().parents[1]
REVISION = "5680af2b668e57d514252a2afcadc70c8e9e2d90"
PIN = "0b9a9e338c5185680718b8bdc8346d398631f244c5a766a108e912d8f38d504a"
ARMS = ("baseline", "candidate")
TESTS = [["python", "-B", "-m", "unittest", "discover", "-s", "tests",
          "-p", f"test_m{i}*.py"] for i in range(1, 5)]
POLICY = dict(workers=4, parallel_groups=[[1, 2, 3, 4]], early=[4])
COMPACT = dict(mode="compact", predecessor_chars=800)


def digest(files):
    h = hashlib.sha256()
    for name, data in sorted(files.items()):
        h.update(name.encode() + b"\0" + data + b"\0")
    return h.hexdigest()


def stage(source, target, *, baseline):
    # Import only bytes already hashed. Do not import the supplied checkout's
    # benchmark helpers, site customization files, extension modules or bytecode.
    files = {p.name: p.read_bytes().replace(b"\r\n", b"\n")
             for p in (source / "batchrelay").glob("*.py")}
    fingerprint = digest(files)
    if "__init__.py" not in files or baseline and fingerprint != PIN:
        raise ValueError("Expected the pinned v0.3.0 package")
    package = target / "batchrelay"
    package.mkdir(parents=True)
    for name, data in files.items():
        (package / name).write_bytes(data)
    helpers = target / "benchmarks"
    helpers.mkdir()
    for name in ("__init__.py", "trial.py", "compare.py"):
        (helpers / name).write_bytes((SOURCE / "benchmarks" / name).read_bytes())
    return fingerprint


def outputs(fault):
    result = {}
    for i in range(1, 5):
        upper = 5 if fault and i == 4 else i
        result[f"m{i}"] = (f"m{i}.py", (
            f"def clamp(value: int) -> int:\n    return max(-{i}, min({upper}, value))\n").encode())
        result[f"t{i}"] = (f"tests/test_m{i}_extra.py", (
            f"import unittest\nfrom m{i} import clamp\n\n\n"
            "class Boundary(unittest.TestCase):\n"
            "    def test_upper(self):\n"
            f"        self.assertEqual(clamp({i + 1}), {i}, 'UPPER_LIMIT_{i}')\n").encode())
    return result


def plan(base, agents, candidate):
    contracts = {f"m{i}": f"m{i}.clamp(value: int) -> int clips to [-{i}, {i}] inclusive."
                 for i in range(1, 5)}
    modules = []
    for name, (path, _) in sorted(outputs(False).items()):
        target = f"m{name[1]}"
        test = name.startswith("t")
        goal = (f"Add a unittest for {target}'s upper boundary plus one." if test
                else f"Implement {target}.clamp as specified.")
        module = dict(id=name, goal=goal, allowed=[path])
        if candidate:
            module.update(kind="fault" if name == "t4" else "tests" if test else "implementation",
                          consumes=[target])
            if name == "t4":
                module["acceptance"] = [TESTS[3]]
        elif test:
            module["depends_on"] = [target]
        modules.append(module)
    task = dict(goal="Implement and independently test four integer clamps.",
                context="Pure Python, integer inputs only. The coordinator runs joint checks.",
                allowed=[m["allowed"][0] for m in modules], modules=modules)
    pool = dict(max_agents=agents, max_turns=64, max_revisions=0,
                cpu_limit_percent=0, memory_per_weight_mib=0)
    spec = dict(repo="benchmark/fixture", branch="main", revision=base, first=1, tasks=[task],
                pool=pool, tests=TESTS, workflows=["local.yml"], minutes=60, turn_minutes=6)
    if candidate:
        task["contracts"] = contracts
        pool["prioritize"] = 1
        spec.update(context_policy=COMPACT, test_policy=POLICY)
    else:
        task["context"] += " " + " ".join(contracts.values())
    return spec


class BoundaryFailure(RuntimeError):
    """Only the expected fourth boundary assertion qualifies as fault detection."""


class Fixture:
    def __init__(self, fault, delay):
        self.files = outputs(fault)
        self.fault, self.delay = fault, delay
        self.lock = threading.Lock()
        self.prompt_bytes = self.active = self.peak_tests = 0
        self.passed, self.detected = [], None

    def run(self, cwd, prompt, writable, thread_id, on_thread, checkpoint, timeout):
        tid = thread_id or str(uuid.uuid4())
        on_thread(tid)
        checkpoint()
        with self.lock:
            self.prompt_bytes += len(prompt.encode())
        if writable:
            name = re.search(r"^Module ID: ([mt][1-4])$", prompt, re.MULTILINE)[1]
            path, content = self.files[name]
            time.sleep(self.delay)
            checkpoint()
            (cwd / path).write_bytes(content)
            answer = dict(status="ready", summary=f"Wrote {path}",
                          evidence="Awaiting integrated tests", risks="Scripted fixture")
        elif ticket := re.search(r"^ACK [^\n]+", prompt, re.MULTILINE):
            return tid, ticket[0]
        else:
            head = re.search(r'"head":"([0-9a-f]{40})"', prompt)[1]
            answer = dict(head=head, verdict="approve", reason="Scripted review")
        return tid, json.dumps(answer)

    def test(self, exe, cwd, argv, check, timeout):
        from batchrelay.checks import env

        index = TESTS.index(argv) + 1
        check()
        with self.lock:
            self.active += 1
            self.peak_tests = max(self.peak_tests, self.active)
        try:
            result = subprocess.run([sys.executable, "-S", *argv[1:]], cwd=cwd, env=env(),
                                    timeout=timeout, capture_output=True)
            log = result.stderr
            if b"Ran 2 tests" not in log:
                raise RuntimeError("Unexpected unittest count")
            if (self.fault and index == 4 and result.returncode == 1
                    and b"AssertionError: 5 != 4 : UPPER_LIMIT_4" in log
                    and b"ERROR:" not in log):
                self.detected = time.perf_counter()
                raise BoundaryFailure()
            result.check_returncode()
            with self.lock:
                self.passed.append(index)
        finally:
            with self.lock:
                self.active -= 1
        check()


def measure(root, candidate, agents, delay, fault):
    from batchrelay import __version__
    from batchrelay.config import parse, require
    from batchrelay.engine import Engine
    from batchrelay.state import Journal
    from benchmarks.trial import LocalAPI, seed

    class LocalEngine(Engine):
        def finish_candidate(self, j, repo, job):
            d = j.data
            require(sorted(d["paths"]) == sorted(self.p["tasks"][0]["allowed"])
                    and d["passed"] == 4 and d["review"]["verdict"] == "approve"
                    and d["review"]["head"] == d["head"], "Unverified result")
            j.mark("complete", merged=d["head"])

    origin, base, _ = seed(root, 4)
    path = root / "plan.json"
    path.write_text(json.dumps(plan(base, agents, candidate)), encoding="utf-8")
    fixture = Fixture(fault, delay)
    engine = LocalEngine(parse(path), root, LocalAPI(base), fixture, None, test=fixture.test)
    engine.url, engine.trial_mode = str(origin), "scripted"
    start = time.perf_counter()
    try:
        engine.run(1)
    except BoundaryFailure:
        require(fault, "Unexpected failure")
    elapsed = time.perf_counter() - start
    data = Journal(root, 1).data
    stats = json.loads((root / "metrics/batch-001/metrics.json").read_text("utf-8"))
    workers = stats["concurrency"]
    tree = root / "1/src"
    expected = dict(fixture.files.values())
    actual = {p: (tree / p).read_bytes() for p in expected}
    require(actual == expected, "Unexpected output bytes")
    require(stats["coverage"] == "full" and stats["mode"] == "scripted"
            and stats["sessions"] == stats["turns"] == (9 if fault else 10)
            and stats["usage"]["prompt_bytes"] == fixture.prompt_bytes
            and set(workers["worker_s"]) == fixture.files.keys()
            and 1 <= workers["peak_workers"] <= agents
            and 1 <= fixture.peak_tests <= (min(agents, 4) if candidate else 1),
            "Incomplete or inconsistent measurements")
    if fault:
        require(fixture.detected and stats["status"] == "halted" and "review" not in data
                and "merged" not in data and fixture.passed == ([] if candidate else [1, 2, 3]),
                "Fault was not rejected as expected")
    else:
        require(stats["status"] == "complete" and data["phase"] == "complete"
                and sorted(fixture.passed) == ([1, 2, 3, 4, 4] if candidate else [1, 2, 3, 4]),
                "Incomplete candidate suite")
    return dict(ok=True, version=__version__, base=base, output_sha256=digest(actual),
                delivered=not fault, elapsed_s=round(elapsed, 6),
                detection_s=round(fixture.detected - start, 6) if fault else None,
                tests_passed=len(fixture.passed), tests_failed=int(fault),
                peak_tests=fixture.peak_tests, prompt_bytes=fixture.prompt_bytes,
                **{key: workers[key] for key in ("peak_workers", "worker_window_s", "agent_s",
                                                 "overlap_s", "overlap_ratio", "utilization")})


def child():
    with tempfile.TemporaryDirectory(prefix="relay-ab-") as root, redirect_stdout(io.StringIO()):
        result = measure(Path(root).resolve(), **json.load(sys.stdin))
    print(json.dumps(result, allow_nan=False))


def sample(package, **settings):
    from batchrelay.checks import env

    code = ("import sys; sys.path.insert(0,sys.argv[1]); "
            "from benchmarks.compare import child; child()")
    try:
        proc = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", code, str(package)],
                              cwd=package, env=env(), capture_output=True, timeout=1200,
                              input=json.dumps(settings).encode(), check=True)
        return json.loads(proc.stdout)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        # Never persist a child traceback, stderr, command line, prompt or local path.
        return dict(ok=False, error=type(exc).__name__)


def order(repeat):
    for i in range(repeat):
        for arm in ARMS if i % 2 == 0 else ARMS[::-1]:
            yield i + 1, arm


def summary(runs):
    """Refuse performance claims if any sample or equivalence check failed."""
    counts = {arm: sum(r["ok"] for r in runs if r["arm"] == arm) for arm in ARMS}
    completed = sum(counts.values())
    result = dict(attempted=len(runs), valid=completed, failed=len(runs) - completed,
                  deliveries=sum(r.get("delivered", False) for r in runs),
                  expected_rejections=sum(r["ok"] and not r["delivered"] for r in runs))
    pairs = {(r["sample"], r["arm"]) for r in runs}
    result["comparable"] = bool(runs and completed == len(runs)
                                and len(pairs) == len(runs)
                                and all((i, arm) in pairs for i, _ in pairs for arm in ARMS)
                                and len({(r["base"], r["output_sha256"]) for r in runs}) == 1)
    if not result["comparable"]:
        return result
    primary = "detection_s" if result["expected_rejections"] else "elapsed_s"
    for arm in ARMS:
        group = [r for r in runs if r["arm"] == arm]
        result[arm] = {"median_" + key: statistics.median(r[key] for r in group)
                       for key in ("elapsed_s", "detection_s", "prompt_bytes", "peak_workers",
                                   "overlap_ratio", "overlap_s", "peak_tests")
                       if all(r[key] is not None for r in group)}
    result["primary"] = primary
    a, b = (result[arm]["median_" + primary] for arm in ARMS)
    result["speedup"] = round(a / b, 6) if b else None
    return result


def compare(args):
    report = dict(schema=1, mode="scripted", baseline_revision=REVISION,
                  agents=args.agents, worker_delay_s=args.delay, repeat=args.repeat, modules=8,
                  design={
                      "real": "Local Git, coordinator, integration and Python unittest",
                      "simulated": "Intake, workers, reviewer and remote CI. No publication.",
                      "clock": "Engine.run including metrics; excludes seed and interpreter startup",
                      "baseline": "4 implementations then 4 test authors; serial groups 1..4",
                      "candidate": "One wave via frozen contracts; test priority; early group 4 "
                                   "then full parallel suite on success",
                      "fault": "m4.clamp(5) returns 5; detect the specific group 4 assertion",
                      "scope": "Combined plan and engine changes. No live model or token estimate.",
                      "cpu_memory_probes": False, "context_policy": COMPACT, "test_policy": POLICY,
                  }, source_sha256={}, runs=[], summary={})
    with tempfile.TemporaryDirectory(prefix="relay-code-") as tmp:
        packages = {arm: Path(tmp).resolve() / arm for arm in ARMS}
        for arm, package in packages.items():
            base = arm == "baseline"
            report["source_sha256"][arm] = stage(args.baseline if base else SOURCE, package,
                                                baseline=base)
        scenarios = ("success", "fault") if args.scenario == "both" else (args.scenario,)
        for scenario in scenarios:
            runs = []
            for i, arm in order(args.repeat):
                print(f"Sample {i}: {scenario} {arm}", file=sys.stderr, flush=True)
                result = sample(packages[arm], candidate=arm == "candidate", agents=args.agents,
                                delay=args.delay, fault=scenario == "fault")
                runs.append(dict(scenario=scenario, sample=i, arm=arm, **result))
            report["runs"].extend(runs)
            report["summary"][scenario] = summary(runs)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--agents", type=int, default=8, choices=range(1, 9))
    parser.add_argument("--delay", type=float, default=1, help="Scripted seconds per worker")
    parser.add_argument("--repeat", type=int, default=2, choices=range(1, 21))
    parser.add_argument("--scenario", choices=["success", "fault", "both"], default="success")
    parser.add_argument("--output", type=Path, help="Optional new JSON file")
    args = parser.parse_args()
    if not 0 <= args.delay <= 60:
        parser.error("Choose a worker delay between 0 and 60 seconds")
    if args.output and args.output.exists():
        parser.error("Choose a new output path")
    try:
        report = compare(args)
    except (ValueError, OSError):
        parser.error("Check the v0.3.0 source pin and temporary workspace")
    output = json.dumps(report, indent=2, allow_nan=False)
    print(output)
    if args.output:
        try:
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(output + "\n")
        except OSError:
            parser.error("Cannot create the output file")
    return 0 if all(r["comparable"] for r in report["summary"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
