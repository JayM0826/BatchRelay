"""Opt-in local Git delivery with real Codex developers, reviewers and sandbox tests."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time

from benchmarks import compare_v06 as bench


CHECKS = {
    2: """
    def test_clamp_to(self):
        from m2 import clamp_to
        for bound in (0, 1, 2, 4, 99, 2**64):
            for value in (-2**70, -bound-1, -bound, -1, 0, 1, bound, bound+1, 2**70):
                result = clamp_to(value, bound)
                self.assertIs(type(result), int)
                self.assertEqual(result, min(bound, max(-bound, value)))
""",
    4: """
    def test_delegation(self):
        import m2
        from unittest.mock import patch
        with patch.object(m2, "clamp_to", wraps=m2.clamp_to) as helper:
            self.assertEqual(clamp(11), 4)
            helper.assert_called_once_with(11, 4)
""",
}


class Live:
    def __init__(self, delegate):
        self.delegate = delegate
        self.calls, self.tests = [], []
        self.lock = threading.Lock()

    def run(self, cwd, prompt, writable, thread_id, on_thread, checkpoint, timeout):
        name = re.search(r"^Module ID: ([abcd])$", prompt, re.M)[1] if writable else None
        start, ok = time.perf_counter(), False
        try:
            result = self.delegate.run(cwd, prompt, writable, thread_id, on_thread, checkpoint, timeout)
            ok = True
            return result
        finally:
            with self.lock:
                self.calls.append((start, time.perf_counter(), name, ok))

    def test(self, exe, cwd, argv, check, timeout):
        from batchrelay.checks import run_test
        ok = False
        try:
            run_test(exe, cwd, argv, check, timeout)
            ok = True
        finally:
            with self.lock:
                self.tests.append((bench.TESTS.index(argv) + 1, ok))


def run(output, candidate):
    from batchrelay import __version__
    from batchrelay.codex import Codex, resolve_codex
    from batchrelay.config import parse, require
    from batchrelay.engine import Engine
    from batchrelay.state import Journal
    from benchmarks.trial import seed

    executable = resolve_codex()
    agent = Live(Codex(executable))
    version = agent.delegate.probe()
    with tempfile.TemporaryDirectory(prefix="relay-live-") as tmp:
        folder = Path(tmp).resolve()
        origin, base, _ = seed(folder, 4, extra_checks=CHECKS)
        config = bench.plan(base, 4, candidate)
        config["context"] = ("Python 3.11. Only integer inputs and nonnegative integer bounds are "
                             "in scope. Only the requested clamp functions belong to each batch. Tests for "
                             "later batches are present from the start, and may fail until then.")
        for task in config["tasks"]:
            for module in task["modules"]:
                key = module["id"]
                i = list(bench.OWNER).index(key) + 1
                module["goal"] += (f" Create m{i}.py with clamp(value: int) -> int saturating "
                                    f"integers to [-{i}, {i}]. Check only tests/test_m{i}.py.")
                if key == "b":
                    module["goal"] += " clamp_to saturates to [-bound, bound] for nonnegative bounds."
                if key == "d":
                    module["goal"] += " Import m2 and call m2.clamp_to(value, 4) directly."
        file = folder / "plan.json"
        file.write_text(json.dumps(config), encoding="utf-8")
        home = folder / "home"
        api = bench.Service(origin, base, 0)
        engine = Engine(parse(file), home, api, agent, executable, test=agent.test)
        engine.url, engine.trial_mode, engine.codex_version = str(origin), "live", version
        begin = time.perf_counter()
        report = dict(version=__version__, codex=version, mode="live-local-git", base=base, ok=False)
        try:
            engine.run(3)
            elapsed = time.perf_counter() - begin
            batches = [Journal(home, n).data for n in range(1, 4)]
            report["adopted"] = [len(d.get("pipeline", {}).get("adopted", [])) for d in batches]
            require(len(api.handoffs) == len(api.merges) == 3, "Missing delivery")
            for n, (d, (parent, head, merged)) in enumerate(zip(batches, api.merges)):
                require(d["phase"] == "complete" and d["base"] == parent and d["merged"] == merged
                        and d["head"] == d["review"]["head"] == d["test_evidence"]["revision"] == head
                        and d["review"]["verdict"] == "approve" and d["passed"] == n + 1
                        and api.ref(merged + "^{tree}") == api.ref(head + "^{tree}")
                        and sorted(d["paths"]) == sorted(bench.FILES[k] for k in bench.BATCHES[n]),
                        "Inconsistent local delivery")
            require(len(agent.calls) == 10 and len(agent.tests) == 10 + sum(report["adopted"]),
                    "Unexpected invocation count")
            report.update(elapsed_s=round(elapsed, 6), ok=True)
        finally:
            report["reviews"] = [(Journal(home, i).data.get("review") or {}).get("verdict")
                                 for i in range(1, 4)]
            report.update(bench.stats(agent.calls, agent.tests, api.handoffs, api.waits, begin))
            with output.open("x", encoding="utf-8") as stream:
                json.dump(report, stream, indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true", required=True, help="Use actual Codex quota")
    parser.add_argument("--arm", choices=["baseline", "candidate"], required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Provide a new output file")
    with tempfile.TemporaryDirectory(prefix="relay-package-") as tmp:
        package = Path(tmp).resolve()
        print(bench.stage(package, args.arm == "baseline"), flush=True)
        (package / "benchmarks" / "live_v06.py").write_bytes(Path(__file__).read_bytes())
        code = ("import sys; from pathlib import Path;sys.path.insert(0,sys.argv[1]);"
                "from benchmarks.live_v06 import run;run(Path(sys.argv[2]),sys.argv[3]=='candidate')")
        subprocess.run([sys.executable, "-I", "-B", "-c", code, str(package),
                        str(args.output.resolve()), args.arm], cwd=package, check=True)


if __name__ == "__main__":
    main()
