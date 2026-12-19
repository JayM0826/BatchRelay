"""Paired, offline BatchRelay v0.4/v0.5 benchmark. See benchmarks/V05.md.

Run from a clone containing the pinned release. Python tests and local Git
(including the delivery refs) are real. All agent and service replies are scripted.
"""
import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

from benchmarks.compare import ARMS, COMPACT, Fixture, SOURCE, digest, order

REVISION = "942a1f3a3a85bf9ce2c5a7726c19893fbff4b7c3"
PIN = "401ff7ca1ae12860e703ce7c3091c0e98279407709e98dc69198fa7eeb4a6c01"
TESTS = [["python", "-B", "-m", "unittest", "discover", "-s", "tests",
          "-p", f"test_m[{group}].py"] for group in ("1-4", "5-8")]
CONTRACT = "m1 exports clamp_to(value: int, bound: int) for a symmetric integer clamp."


def git(cwd, *args):
    from batchrelay.checks import env

    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Local",
                           "-c", "user.email=local@localhost.invalid", *args],
                          cwd=cwd, env=env(), capture_output=True, check=True, timeout=60).stdout


def stage(target, baseline):
    if baseline:
        blob = git(SOURCE, "archive", "--format=tar", REVISION, "batchrelay")
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:") as tar:
            files = {member.name.split("/")[1]: tar.extractfile(member).read()
                     for member in tar if member.isfile()
                     and re.fullmatch(r"batchrelay/[a-z_]+\.py", member.name)}
    else:
        files = {p.name: p.read_bytes() for p in (SOURCE / "batchrelay").glob("*.py")}
    files = {k: v.replace(b"\r\n", b"\n") for k, v in files.items()}
    fingerprint = digest(files)
    if "__init__.py" not in files or baseline and fingerprint != PIN:
        raise ValueError("Unexpected package fingerprint")
    for name, data in files.items():
        path = target / "batchrelay" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    helpers = target / "benchmarks"
    helpers.mkdir()
    for name in ("__init__.py", "compare.py", "trial.py", "compare_v05.py"):
        (helpers / name).write_bytes((SOURCE / "benchmarks" / name).read_bytes())
    return fingerprint


def plan(base, agents, dynamic):
    modules = []
    for i in range(1, 9):
        modules.append(dict(id=f"m{i}", goal=f"Implement m{i}.clamp for bound {i}.",
                            allowed=[f"m{i}.py"], consumes=["clamp"],
                            depends_on=["m1"] if i >= 5 else []))
    task = dict(goal="Implement eight integer clamps. m5 through m8 use m1.clamp_to.",
                contracts={"clamp": CONTRACT}, allowed=[m["allowed"][0] for m in modules],
                modules=modules)
    pool = dict(max_agents=agents, max_turns=10, max_revisions=0, prioritize=1,
                cpu_limit_percent=0, memory_per_weight_mib=0)
    if dynamic:
        pool["dynamic"] = 1
    return dict(repo="benchmark/fixture", branch="main", revision=base, first=1,
                tasks=[task], pool=pool, tests=TESTS, workflows=["local.yml"],
                context_policy=COMPACT, minutes=60, turn_minutes=6)


def source(i):
    if i == 1:
        return (b"def clamp_to(value, bound):\n    return max(-bound, min(bound, value))\n\n"
                b"def clamp(value):\n    return clamp_to(value, 1)\n")
    if i < 5:
        return f"def clamp(value):\n    return max(-{i}, min({i}, value))\n".encode()
    return f"from m1 import clamp_to\n\ndef clamp(value):\n    return clamp_to(value, {i})\n".encode()


class Interrupted(RuntimeError):
    """Injected temporary runner outage. It cannot be mistaken for an assertion."""


class Workers(Fixture):
    def __init__(self, fault, delay):
        super().__init__(fault, delay)
        self.turns, self.writes, self.first = 0, 0, {}

    def run(self, cwd, prompt, writable, thread_id, on_thread, checkpoint, timeout):
        with self.lock:
            self.turns += 1
        if not writable:
            return super().run(cwd, prompt, False, thread_id, on_thread, checkpoint, timeout)
        started = time.perf_counter()
        index = int(re.search(r"^Module ID: m([1-8])$", prompt, re.MULTILINE)[1])
        if CONTRACT not in prompt or (index >= 5 and (cwd / "m1.py").read_bytes() != source(1)):
            raise RuntimeError("Missing dependency or shared contract")
        delay = self.delay * (0.1 if index == 1 else 2 if index < 5 else 1.5)
        tid = thread_id or str(uuid.uuid4())
        on_thread(tid)
        checkpoint()
        time.sleep(delay)
        checkpoint()
        (cwd / f"m{index}.py").write_bytes(source(index))
        with self.lock:
            self.writes += 1
            self.first.setdefault(index, (started, time.perf_counter()))
        return tid, json.dumps(dict(status="ready", summary=f"Implemented m{index}",
                                    evidence="Joint tests pending", risks="Scripted worker"))

    def test(self, exe, cwd, argv, check, timeout):
        from batchrelay.checks import env

        check()
        number = TESTS.index(argv) + 1
        if self.fault and number == 2 and self.detected is None:
            # Simulate a runner that exits before accepting the second group.
            p = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", "raise SystemExit(75)"],
                               cwd=cwd, env=env(), timeout=timeout, capture_output=True)
            if p.returncode != 75:
                raise RuntimeError("Unexpected runner failure")
            self.detected = time.perf_counter()
            raise Interrupted("Sandboxed test failed (exit 75)")
        p = subprocess.run([sys.executable, "-S", *argv[1:]], cwd=cwd, env=env(), timeout=timeout,
                           capture_output=True, check=True)
        if b"Ran 4 tests" not in p.stderr:
            raise RuntimeError("Unverified test group")
        self.passed.append(number)
        check()


class LocalService:
    """Only the disposable bare repo receives refs. No remote client or credentials."""
    def __init__(self, origin, base):
        self.origin, self.base = origin, base
        self.links, self.notes = {}, {}
        self.issued = self.closed = False
        self.head = None

    def ref(self, name):
        return git(self.origin, "rev-parse", "--verify", name).decode().strip()

    def main(self):
        return self.ref("refs/heads/main")

    def blockers(self, *args):
        return []

    def ci(self, *args):
        return True

    def issue(self, title, body):
        self.issued = True
        return 1

    def pull(self, branch, title, body):
        self.branch = branch
        self.head = self.ref("refs/heads/" + branch)
        self.tip = git(self.origin, "commit-tree", self.head + "^{tree}", "-p", self.base,
                       "-p", self.head, "-m", "Local merge").decode().strip()
        git(self.origin, "update-ref", "refs/pull/2/merge", self.tip)
        return 2

    def pr(self, n):
        return dict(head=dict(sha=self.head, ref=self.branch), base=dict(sha=self.base),
                    state="open", draft=False, mergeable=True, mergeable_state="clean")

    def merge(self, n, head, base, branch):
        if (n, head, base, branch) != (2, self.head, self.base, self.branch):
            raise RuntimeError("Unexpected local merge")
        git(self.origin, "update-ref", "refs/heads/main", self.tip, base)
        return self.tip

    def comment_once(self, n, body):
        self.notes[n] = body

    def close(self, n):
        self.closed = n == 1


def measure(root, candidate, agents, delay, fault):
    from batchrelay import __version__
    from batchrelay.config import parse, require
    from batchrelay.engine import Engine
    from batchrelay.state import Journal
    from benchmarks.trial import seed

    origin, base, _ = seed(root, 8)
    path = root / "plan.json"
    path.write_text(json.dumps(plan(base, agents, candidate)), encoding="utf-8")
    policy = parse(path)
    workers = Workers(fault, delay)

    def runner(home, service):
        engine = Engine(policy, home, service, workers, None, test=workers.test)
        engine.url, engine.trial_mode = str(origin), "scripted"
        return engine

    home = root / "initial"
    api = LocalService(origin, base)
    recovery = "none"
    first_head = resume = None
    start = time.perf_counter()
    try:
        runner(home, api).run(1)
    except Interrupted:
        d = Journal(home, 1).data
        require(fault and d["phase"] == "candidate" and d.get("review") is None and api.head is None
                and workers.passed == [1] and workers.writes == 8 and api.main() == base,
                "Interrupted gate was not cleanly stopped")
        first_head = d["head"]
        resume = time.perf_counter()
        try:
            runner(home, api).run(1, recover=True)
            require(candidate, "Unexpected baseline resume")
            recovery = "resume"
        except RuntimeError as exc:
            if candidate or str(exc) != "Existing claim. No blind retry of prior work":
                raise
            # Simulate a fresh authorized development pass, never edit the halted journal.
            recovery = "restart"
            home = root / "restart"
            api = LocalService(origin, base)
            runner(home, api).run(1)
    end = time.perf_counter()
    data = Journal(home, 1).data
    stats = json.loads((root / "initial/metrics/batch-001/metrics.json").read_text("utf-8"))
    concurrency = stats["concurrency"]
    require(stats["coverage"] == "full" and stats["mode"] == "scripted"
            and 1 <= concurrency["peak_workers"] <= agents
            and set(concurrency["worker_s"]) == {f"m{i}" for i in range(1, 9)},
            "Incomplete worker observations")
    require(data["phase"] == "complete" and data["merged"] == api.main()
            and api.issued and api.closed and api.notes[1] == api.notes[2]
            and data["review"]["verdict"] == "approve" and data["review"]["head"] == api.head
            and data["test_evidence"]["revision"] == api.head and data["passed"] == len(TESTS)
            and workers.passed == ([1, 1, 2] if fault else [1, 2])
            and workers.writes == (16 if recovery == "restart" else 8)
            and (recovery != "resume" or first_head == api.head), "Inconsistent delivery")
    actual = {f"m{i}.py": (home / "1/src" / f"m{i}.py").read_bytes() for i in range(1, 9)}
    require(sorted(data["paths"]) == sorted(actual)
            and all(actual[f"m{i}.py"] == source(i) for i in range(1, 9)), "Wrong outputs")
    latest_root = max(workers.first[i][1] for i in (2, 3, 4))
    early = sum(workers.first[i][0] < latest_root for i in range(5, 9))
    return dict(ok=True, version=__version__, base=base, output_sha256=digest(actual),
                tree=api.ref("main^{tree}"), elapsed_s=round(end - start, 6),
                recovery=recovery, recovery_s=round(end - resume, 6) if resume else None,
                writes=workers.writes, turns=workers.turns, successors_before_last_root=early,
                passed_groups=workers.passed, final_tests=8, delivered=True,
                **{k: concurrency[k] for k in ("peak_workers", "avg_workers", "worker_window_s",
                                              "agent_s", "overlap_s", "overlap_ratio")})


def child():
    with tempfile.TemporaryDirectory(prefix="br5-") as tmp, redirect_stdout(io.StringIO()):
        result = measure(Path(tmp).resolve(), **json.load(sys.stdin))
    print(json.dumps(result, allow_nan=False))


def sample(package, **settings):
    from batchrelay.checks import env

    code = ("import sys;sys.path.insert(0,sys.argv[1]);"
            "from benchmarks.compare_v05 import child;child()")
    try:
        proc = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", code, str(package)],
                              cwd=package, env=env(), capture_output=True, timeout=1200,
                              input=json.dumps(settings).encode(), check=True)
        return json.loads(proc.stdout)
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        return dict(ok=False, error=type(exc).__name__)


def summary(rows, repeat, fault):
    pairs = {(i, a) for i, a in order(repeat)}
    report = dict(attempted=len(rows), valid=sum(r["ok"] for r in rows), comparable=False)
    if (not pairs or len(rows) != len(pairs) or {(r["sample"], r["arm"]) for r in rows} != pairs
            or not all(r["ok"] and r["delivered"] and r["final_tests"] == 8
                       and r["passed_groups"] == ([1, 1, 2] if fault else [1, 2])
                       and r["recovery"] == (("restart" if r["arm"] == "baseline" else "resume")
                                             if fault else "none") for r in rows)
            or len({(r["base"], r["tree"], r["output_sha256"]) for r in rows}) != 1):
        return report
    report["comparable"] = True
    keys = ["elapsed_s", "peak_workers", "avg_workers", "overlap_s", "overlap_ratio",
            "turns", "writes", "successors_before_last_root"]
    if fault:
        keys.append("recovery_s")
    for arm in ARMS:
        group = [r for r in rows if r["arm"] == arm]
        report[arm] = {"median_" + k: statistics.median(r[k] for r in group) for k in keys}
    a, b = (report[arm]["median_elapsed_s"] for arm in ARMS)
    report["speedup"] = round(a / b, 6) if b else None
    return report


def compare(args):
    report = dict(schema=1, mode="scripted", baseline_revision=REVISION,
                  agents=args.agents, delay_s=args.delay, repeat=args.repeat, modules=8,
                  design={
                      "real": "Git checkouts, integration, Python tests, local push and merge refs",
                      "scripted": "Workers, review, service responses, CI and one runner outage",
                      "clock": "Engine.run through handover, excluding fixture seed and child startup",
                      "graph": "m1=0.1x, m2..4=2x; m5..8=1.5x each, depending only on m1",
                      "fault": "Group 2 unavailable once. Baseline requires new full pass; "
                               "candidate must resume exactly the same head and rerun both groups.",
                      "concurrency": "First development pass only. CPU/memory probes disabled.",
                      "scope": "No live Codex, sandbox or service performance claims.",
                  }, source_sha256={}, runs=[], summary={})
    with tempfile.TemporaryDirectory(prefix="relay-code-") as tmp:
        packages = {arm: Path(tmp).resolve() / arm for arm in ARMS}
        for arm, package in packages.items():
            report["source_sha256"][arm] = stage(package, arm == "baseline")
        scenarios = ("success", "fault") if args.scenario == "both" else (args.scenario,)
        for scenario in scenarios:
            rows = []
            for i, arm in order(args.repeat):
                print(f"Sample {i}: {scenario} {arm}", file=sys.stderr, flush=True)
                row = sample(packages[arm], candidate=arm == "candidate", agents=args.agents,
                             delay=args.delay, fault=scenario == "fault")
                rows.append(dict(scenario=scenario, sample=i, arm=arm, **row))
            report["runs"].extend(rows)
            report["summary"][scenario] = summary(rows, args.repeat, scenario == "fault")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--agents", type=int, default=8, choices=range(1, 9))
    parser.add_argument("--delay", type=float, default=3)
    parser.add_argument("--repeat", type=int, default=3, choices=range(1, 21))
    parser.add_argument("--scenario", choices=["success", "fault", "both"], default="both")
    parser.add_argument("--output", type=Path, help="Optional new JSON report")
    args = parser.parse_args()
    if not 0 <= args.delay <= 60:
        parser.error("Use a delay between 0 and 60 seconds")
    if args.output and args.output.exists():
        parser.error("Choose a new output path")
    try:
        report = compare(args)
    except (ValueError, OSError, subprocess.SubprocessError, tarfile.TarError):
        parser.error("Check the pinned Git history and temporary workspace")
    output = json.dumps(report, indent=2, allow_nan=False)
    if args.output:
        try:
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(output + "\n")
        except OSError:
            parser.error("Cannot create the output file")
    print(output)
    return 0 if all(r["comparable"] for r in report["summary"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
