"""Alternate isolated v0.5 and v0.6 delivery runs against an offline bare Git repository.

Workers, review, GitHub and CI timings are scripted. The coordinator, private Git
checkouts, scoped changes, Python tests, push, merge refs and handover are real.
"""
import argparse
from collections import Counter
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

from benchmarks.compare import ARMS, COMPACT, Fixture, SOURCE, TESTS, digest, order
from benchmarks.compare_v05 import LocalService, git

REVISION = "a7831da1f6a49ef1aa95460802afb7f86b7dec39"
PIN = "b19b5fa5d4990ac267813f400d73a1b38fe9524bb1c6bee43944a78aaad107b7"
BATCHES = ("a", "b", "cd")
OWNER = {name: n for n, names in enumerate(BATCHES, 1) for name in names}
SOURCES = {
    "a": b"def clamp(value):\n    return max(-1, min(value, 1))\n",
    "b": (b"def clamp_to(value, bound):\n    return max(-bound, min(value, bound))\n\n"
          b"def clamp(value):\n    return clamp_to(value, 2)\n"),
    "c": b"def clamp(value):\n    return max(-3, min(value, 3))\n",
    "d": b"from m2 import clamp_to\n\ndef clamp(value):\n    return clamp_to(value, 4)\n",
}
FILES = {name: f"m{i}.py" for i, name in enumerate(OWNER, 1)}


def stage(target, baseline):
    if baseline:
        blob = git(SOURCE, "archive", "--format=tar", REVISION, "batchrelay")
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:") as tar:
            files = {m.name.split("/")[1]: tar.extractfile(m).read()
                     for m in tar if m.isfile() and re.fullmatch(r"batchrelay/[a-z0-9_]+\.py", m.name)}
    else:
        files = {p.name: p.read_bytes() for p in (SOURCE / "batchrelay").glob("*.py")}
    files = {name: data.replace(b"\r\n", b"\n") for name, data in files.items()}
    fingerprint = digest(files)
    if "__init__.py" not in files or baseline and fingerprint != PIN:
        raise ValueError("Unexpected package fingerprint")
    for name, data in files.items():
        path = target / "batchrelay" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    helpers = target / "benchmarks"
    helpers.mkdir()
    for name in ("__init__.py", "compare.py", "trial.py", "compare_v05.py", "compare_v06.py"):
        (helpers / name).write_bytes((SOURCE / "benchmarks" / name).read_bytes())
    return fingerprint


def plan(base, agents, pipeline):
    tasks = []
    for n, names in enumerate(BATCHES, 1):
        modules = []
        for name in names:
            index = list(OWNER).index(name)
            goal = f"Implement clamp with bound {index+1}."
            if name == "b":
                goal += " Export clamp_to(value, bound)."
            if name == "d":
                goal += " Use m2.clamp_to from delivered module b."
            modules.append(dict(id=name, allowed=[FILES[name]], goal=goal, tests=[TESTS[index]]))
        tasks.append(dict(goal=f"Deliver clamp group {n}.", modules=modules,
                          allowed=[FILES[name] for name in names]))
    cfg = dict(repo="benchmark/fixture", branch="main", revision=base, first=1, tasks=tasks,
               pool=dict(max_agents=agents, max_turns=12, max_revisions=0, prioritize=1, dynamic=1,
                         cpu_limit_percent=0, memory_per_weight_mib=0),
               tests=[TESTS[0]], workflows=["local.yml"], context_policy=COMPACT,
               minutes=60, turn_minutes=6)
    if pipeline:
        cfg["pipeline"] = {"lookahead": 2, "early": ["2:b", "3:c"], "depends_on": {"3:d": ["2:b"]}}
    return cfg


class Service(LocalService):
    def __init__(self, origin, base, delay):
        super().__init__(origin, base)
        self.delay = delay
        self.merges, self.handoffs, self.waits = [], [], []

    def issue(self, title, body):
        if len(self.merges) != len(self.handoffs) or self.issued:
            raise RuntimeError("Overlapping publication")
        self.issued = True
        return 2 * len(self.merges) + 1

    def pull(self, branch, title, body):
        self.branch = branch
        self.head = self.ref("refs/heads/" + branch)
        number = 2 * len(self.merges) + 2
        self.tip = git(self.origin, "commit-tree", self.head + "^{tree}", "-p", self.base,
                       "-p", self.head, "-m", "Local merge").decode().strip()
        git(self.origin, "update-ref", f"refs/pull/{number}/merge", self.tip)
        return number

    def ci(self, sha, event, *args):
        if event == "pull_request" and len(self.waits) == len(self.merges):
            start = time.perf_counter()
            time.sleep(self.delay)
            self.waits.append((start, time.perf_counter()))
        return True

    def merge(self, n, head, base, branch):
        if not self.issued or n != len(self.merges) * 2 + 2:
            raise RuntimeError("Unexpected merge")
        if (head, base, branch) != (self.head, self.base, self.branch):
            raise RuntimeError("Wrong local merge inputs")
        result = self.tip
        git(self.origin, "update-ref", "refs/heads/main", result, base)
        self.merges.append((base, head, result))
        self.base = result
        return result

    def close(self, n):
        if n != 2 * len(self.merges) - 1 or not self.notes.get(n) or self.notes[n] != self.notes[n+1]:
            raise RuntimeError("Incomplete handover")
        self.issued = False
        self.handoffs.append(time.perf_counter())


class Agents(Fixture):
    def __init__(self, delay):
        super().__init__(False, delay)
        self.calls, self.tests, self.paths = [], [], {}

    def run(self, cwd, prompt, writable, thread_id, on_thread, checkpoint, timeout):
        start, ok, name = time.perf_counter(), False, None
        try:
            if not writable:
                result = super().run(cwd, prompt, False, thread_id, on_thread, checkpoint, timeout)
            else:
                name = re.search(r"^Module ID: ([abcd])$", prompt, re.MULTILINE)[1]
                with self.lock:
                    self.paths.setdefault(name, cwd.resolve())
                if name == "d" and (cwd / FILES["b"]).read_bytes() != SOURCES["b"]:
                    raise RuntimeError("Missing dependency")
                tid = thread_id or str(uuid.uuid4())
                on_thread(tid)
                checkpoint()
                time.sleep(self.delay * (0.25 if name == "d" else 1))
                checkpoint()
                (cwd / FILES[name]).write_bytes(SOURCES[name])
                result = tid, json.dumps(dict(status="ready", summary=f"Implemented {name}",
                                              evidence="Joint tests pending", risks="Scripted worker"))
            ok = True
            return result
        finally:
            with self.lock:
                self.calls.append((start, time.perf_counter(), name, ok))

    def test(self, exe, cwd, argv, check, timeout):
        from batchrelay.checks import env
        check()
        group = TESTS.index(argv) + 1
        proc = subprocess.run([sys.executable, "-S", *argv[1:]], cwd=cwd, env=env(),
                              timeout=timeout, capture_output=True)
        ok = proc.returncode == 0 and b"Ran 1 test " in proc.stderr
        with self.lock:
            self.tests.append((group, ok))
        if not ok:
            raise RuntimeError("Local Python test failed")
        check()


def stats(calls, tests, handoffs, waits, begin):
    """Wall-time unions over half-open call intervals across the entire chain."""
    done = [name for _, _, name, ok in calls if name and ok]
    workers = [(start, end, name) for start, end, name, _ in calls if name]
    marks = sorted({stamp for a, b, *_ in calls + waits for stamp in (a, b)} | set(handoffs))
    active = overlap = across = ahead = during_ci = 0.0
    peak = all_peak = 0
    for left, right in zip(marks, marks[1:]):
        running = [name for a, b, name in workers if a <= left < b]
        all_peak = max(all_peak, sum(a <= left < b for a, b, *_ in calls))
        if not running:
            continue
        peak = max(peak, len(running))
        owners = {OWNER[name] for name in running}
        dt = right - left
        active += dt
        if len(running) > 1:
            overlap += dt
        if len(owners) > 1:
            across += dt
        if any(a <= left < b for a, b in waits):
            during_ci += dt
        if any(n > 1 and n-2 < len(handoffs) and left < handoffs[n-2] for n in owners):
            ahead += dt
    window = max(b for a, b, _ in workers) - min(a for a, b, _ in workers) if workers else 0
    effort = sum(b-a for a, b, _ in workers)
    early = [name for a, _, name in workers if OWNER[name] > 1 and OWNER[name]-2 < len(handoffs)
             and a < handoffs[OWNER[name]-2]]
    counts = Counter(name for _, _, name in workers)
    return dict(calls=len(calls), writes=len(done), dispatches=len(workers),
                duplicate_writes=len(done)-len(set(done)), duplicate_dispatches=len(workers)-len(counts),
                failed_calls=sum(not ok for *_, ok in calls), test_runs=len(tests),
                failed_tests=sum(not ok for _, ok in tests), peak_workers=peak, peak_calls=all_peak,
                early_starts=len(early), early_modules=sorted(early), agent_s=round(effort, 6),
                worker_window_s=round(window, 6), active_s=round(active, 6), overlap_s=round(overlap, 6),
                avg_workers=round(effort/window, 6) if window else None,
                avg_active_workers=round(effort/active, 6) if active else None,
                overlap_ratio=round(overlap/window, 6) if window else None,
                cross_batch_overlap_s=round(across, 6), ahead_s=round(ahead, 6),
                ci_overlap_s=round(during_ci, 6),
                handover_s=[round(t-begin, 6) for t in handoffs],
                ci_windows_s=[[round(a-begin, 6), round(b-begin, 6)] for a,b in waits],
                worker_windows_s=[[name, round(a-begin, 6), round(b-begin, 6)]
                                  for a,b,name in sorted(workers)])


def verify(home, fixture, service, base):
    from batchrelay.config import require
    from batchrelay.state import Journal

    require(len(service.merges) == len(service.handoffs) == len(service.waits) == 3,
            "Missing delivery")
    require(set(fixture.paths) == set(OWNER) and len(set(fixture.paths.values())) == 4,
            "Missing isolated checkouts")
    groups = Counter(group for group, ok in fixture.tests if ok)
    # One local module check each, plus candidate groups [1], [1,2], [1,3,4].
    expected = Counter({1: 4, 2: 2, 3: 2, 4: 2})
    trees, gates, actual, adopted = [], [], {}, []
    turns = 0
    previous = base
    for n, (parent, head, merge) in enumerate(service.merges, 1):
        d = Journal(home, n).data
        modules = BATCHES[n-1]
        turns += d["turns"]
        ledger = d.get("pipeline", {})
        names = ledger.get("adopted", [])
        require(len(names) == ledger.get("early_turns", 0) and set(names) <= set(modules),
                "Mismatched early work ledger")
        adopted.extend(names)
        expected.update(list(OWNER).index(name) + 1 for name in names)
        count = len(set(modules) | {"a"})
        require(d["phase"] == "complete" and previous == d["base"] == parent and d["merged"] == merge
                and d["head"] == head == d["review"]["head"] == d["test_evidence"]["revision"]
                and d["review"]["verdict"] == "approve" and service.notes[2*n] == d["handover"]
                and sorted(d["paths"]) == sorted(FILES[name] for name in modules)
                and d["passed"] == count == len(d["test_evidence"]["checks"]),
                "Unverified gate or journal")
        for name in modules:
            actual[FILES[name]] = git(service.origin, "show", f"{merge}:{FILES[name]}")
            require(actual[FILES[name]] == SOURCES[name], "Wrong module output")
        tree = service.ref(merge + "^{tree}")
        require(tree == service.ref(head + "^{tree}"), "Wrong delivery tree")
        trees.append(tree)
        gates.append(count)
        previous = merge
    require(previous == service.main(), "Unconfirmed main")
    require(groups == expected and turns == len(fixture.calls), "Unexpected checks or turn ledger")
    return dict(base=base, trees=trees, gates=gates, output_sha256=digest(actual), delivered=True,
                adopted=len(adopted), adopted_modules=sorted(adopted))


def valid(row, candidate, agents):
    return (row.get("delivered") and row["writes"] == row["dispatches"] == 4
            and not any(row[k] for k in ("failed_calls", "failed_tests", "duplicate_writes",
                                          "duplicate_dispatches"))
            and 0 < row["peak_workers"] <= row["peak_calls"] <= agents
            and row["gates"] == [1, 2, 3] and len(row["trees"]) == 3
            and row["adopted_modules"] == row["early_modules"]
            and len(row["adopted_modules"]) == row["adopted"] == row["early_starts"]
            and row["test_runs"] == 10 + row["adopted"]
            and set(row["early_modules"]) <= ({"b", "c"} if candidate else set())
            and (not candidate or agents == 1 or row["early_starts"] > 0)
            and (not candidate or agents < 3 or row["cross_batch_overlap_s"] > 0))


def measure(folder, candidate, agents, delay, ci_delay):
    from batchrelay import __version__
    from batchrelay.config import parse
    from batchrelay.engine import Engine
    from benchmarks.trial import seed

    origin, base, _ = seed(folder, 4)
    file = folder / "plan.json"
    file.write_text(json.dumps(plan(base, agents, candidate)), encoding="utf-8")
    policy = parse(file)
    service = Service(origin, base, ci_delay)
    fixture = Agents(delay)
    home = folder / "home"
    eng = Engine(policy, home, service, fixture, None, test=fixture.test)
    eng.url, eng.trial_mode = str(origin), "scripted"
    row = dict(version=__version__, ok=False, delivered=False)
    begin = time.perf_counter()
    try:
        eng.run(3)
        end = time.perf_counter()
    except Exception as error:
        end = time.perf_counter()
        row["error"] = "engine:" + type(error).__name__
    row.update(elapsed_s=round(end-begin, 6),
               **stats(fixture.calls, fixture.tests, service.handoffs, service.waits, begin))
    if "error" not in row:
        try:
            row.update(verify(home, fixture, service, base))
            row["ok"] = valid(row, candidate, agents)
            if not row["ok"]:
                row["error"] = "unmet_dispatch_or_overlap_expectation"
        except Exception as error:
            row["error"] = "audit:" + type(error).__name__
    return row


def child():
    with tempfile.TemporaryDirectory(prefix="br6-") as tmp, redirect_stdout(io.StringIO()):
        result = measure(Path(tmp).resolve(), **json.load(sys.stdin))
    print(json.dumps(result, allow_nan=False))


def sample(package, **settings):
    from batchrelay.checks import env

    code = ("import sys;sys.path.insert(0,sys.argv[1]);"
            "from benchmarks.compare_v06 import child;child()")
    try:
        child_process = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", code, str(package)],
                                       cwd=package, env=env(), capture_output=True, timeout=1200,
                                       input=json.dumps(settings).encode(), check=True)
        return json.loads(child_process.stdout)
    except (subprocess.SubprocessError, OSError, ValueError) as error:
        # No local paths, source snippets, prompts, exception messages or child logs.
        return dict(ok=False, error=type(error).__name__)


def sequence(arm, repeat):
    return [(i, a) for i, a in order(repeat) if arm in (a, "both")]


def summary(rows, arm, repeat, agents):
    schedule = sequence(arm, repeat)
    report = dict(attempted=len(rows), valid=sum(r["ok"] for r in rows),
                  verified=False, comparable=False)
    if (not schedule or [(r["sample"], r["arm"]) for r in rows] != schedule
            or not all(r["ok"] and valid(r, r["arm"] == "candidate", agents) for r in rows)
            or len({(r["base"], tuple(r["trees"]), r["output_sha256"]) for r in rows}) != 1):
        return report
    report["verified"] = True
    for engine in ARMS:
        group = [row for row in rows if row["arm"] == engine]
        if not group:
            continue
        fields = ("elapsed_s", "worker_window_s", "agent_s", "active_s", "overlap_s", "overlap_ratio",
                  "cross_batch_overlap_s", "ahead_s", "ci_overlap_s", "early_starts", "peak_workers",
                  "avg_workers", "avg_active_workers", "peak_calls", "calls", "writes", "adopted", "test_runs",
                  "duplicate_writes", "duplicate_dispatches", "failed_calls", "failed_tests")
        report[engine] = {"median_" + key: statistics.median(r[key] for r in group) for key in fields}
    if arm == "both":
        report["comparable"] = True
        old, new = (report[key]["median_elapsed_s"] for key in ARMS)
        report["speedup"] = round(old/new, 6)
        report["elapsed_change_pct"] = round((new-old)*100/old, 3)
    return report


def compare(args):
    report = dict(schema=1, mode="scripted", baseline_revision=REVISION, arm=args.arm,
                  agents=args.agents, delay_s=args.delay, ci_delay_s=args.ci_delay,
                  repeat=args.repeat, batches=3, modules=4,
                  design={
                      "real": "Engine.run(3), isolated Git scopes, local unittest processes, "
                              "push, merge, journal, handover",
                      "scripted": "Agent edits, ACK, reviewer, GitHub and CI. No model or network.",
                      "graph": "1:a, 2:b, 3:c+d. d requires delivered b. Workers a,b,c wait delay_s, "
                               "d waits 0.25 times delay_s. One PR wait per batch.",
                      "clock": "Engine.run only. Excludes seeding, interpreter startup and post-run audit.",
                      "window": "First to last writer call across three batches, including idle gaps.",
                      "overlap": "Wall union with >=2 writers. cross_batch_overlap_s requires "
                                 "different owner batches. ci_overlap_s intersects writers and PR waits.",
                      "ahead_s": "Wall union of future writers before previous issue close in handover.",
                      "limits": "CPU/memory probes disabled. No live model, sandbox or CI speed claims.",
                  }, source_sha256={}, runs=[])
    with tempfile.TemporaryDirectory(prefix="relay6-") as tmp:
        packages = {}
        for index, arm in sequence(args.arm, args.repeat):
            if arm not in packages:
                package = Path(tmp).resolve() / arm
                report["source_sha256"][arm] = stage(package, arm == "baseline")
                packages[arm] = package
        for index, arm in sequence(args.arm, args.repeat):
            print(f"Sample {index}: {arm}", file=sys.stderr, flush=True)
            row = sample(packages[arm], candidate=arm == "candidate", agents=args.agents,
                         delay=args.delay, ci_delay=args.ci_delay)
            report["runs"].append(dict(sample=index, arm=arm, **row))
    report["summary"] = summary(report["runs"], args.arm, args.repeat, args.agents)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--arm", choices=["both", *ARMS], default="both",
                        help="Compare both or verify a single implementation")
    parser.add_argument("--agents", type=int, default=8, choices=range(1, 9),
                        help="Concurrent agent cap. Use 3+ to require cross-batch writer overlap.")
    parser.add_argument("--repeat", type=int, default=3, choices=range(1, 21),
                        help="Pair count. Order reverses between pairs.")
    parser.add_argument("--delay", type=float, default=8, help="Seconds per scripted writer, max 60")
    parser.add_argument("--ci-delay", type=float, default=2, help="Seconds per PR wait, max 60")
    parser.add_argument("--output", type=Path, help="New JSON file. Also prints to stdout.")
    args = parser.parse_args()
    if not all(0 <= v <= 60 for v in (args.delay, args.ci_delay)):
        parser.error("Delays must be between 0 and 60 seconds")
    if args.output and args.output.exists():
        parser.error("Choose a new output file")
    try:
        report = compare(args)
    except (ValueError, OSError, tarfile.TarError, subprocess.SubprocessError):
        parser.error("Check the pinned Git history and temporary workspace")
    data = json.dumps(report, indent=2, allow_nan=False)
    if args.output:
        try:
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(data + "\n")
        except OSError:
            parser.error("Cannot create the output file")
    print(data)
    return 0 if report["summary"]["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
