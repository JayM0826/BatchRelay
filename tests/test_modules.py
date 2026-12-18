"""Exercise the modular engine against a pinned local bare origin, without Codex."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from batchrelay.checks import env
from batchrelay.engine import Engine
from batchrelay.modules import _dispatch, summaries
from batchrelay.state import Journal
from batchrelay.vcs import Repo
from benchmarks.trial import CONTEXT, TEST, LocalAPI, MeasuredAgent, policy, seed


def module_check(name):
    # Repeated -k is a union. The extra pattern must never reach a model.
    return TEST + ["-p", f"test_{name}.py", "-k", "test_integer_domain", "-k", "argv-canary"]


class Probe(MeasuredAgent):
    def __init__(self):
        super().__init__(None, 0)
        self.turns = []
        self.barrier = None

    def run(self, cwd, prompt, writable, thread_id, on_thread, checkpoint, timeout):
        if writable:
            role = re.search(r"^Module ID: (m[12])$", prompt, re.M)[1]
        else:
            role = "intake" if re.search(r"^ACK ", prompt, re.M) else "review"
        with self.lock:
            self.turns.append((role, cwd, thread_id, prompt))
        tid, msg = super().run(cwd, prompt, writable, thread_id, on_thread, checkpoint, timeout)
        if not writable:
            return tid, msg
        if self.barrier:
            self.barrier.wait()  # Both independent turns have bound an ID and written a draft.
            if role == "m2":
                raise RuntimeError("Unknown outcome after binding")
        report = json.loads(msg)
        report.update(summary=f"handoff-marker-{role}", evidence="token private-canary",
                      risks=f"private trace {tid}")
        return tid, json.dumps(report)


class OfflineEngine(Engine):
    def finish_candidate(self, j, repo, job):
        j.mark("complete", merged=j.data["head"])


class ModuleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.origin, self.base, self.modules = seed(self.root, 2)
        self.agent = Probe()
        self.checks = []

    def check(self, exe, cwd, argv, checkpoint, timeout):
        checkpoint()
        self.assertIn(argv, [TEST, module_check("m1"), module_check("m2")])
        subprocess.run([sys.executable, *argv[1:]], cwd=cwd, capture_output=True,
                       env=env(), timeout=timeout, check=True)
        self.checks.append((cwd, argv))

    def execute(self, recover=False):
        plan = policy(self.root, self.base, self.modules, 2,
                      {"cpu_limit_percent": 0, "memory_per_weight_mib": 0})
        engine = OfflineEngine(plan, self.root, LocalAPI(self.base), self.agent, None,
                               test=self.check)
        engine.url = str(self.origin)
        with redirect_stdout(StringIO()):
            engine.run(1, recover)
        return Journal(self.root, 1).data

    def test_dependency_context_redaction_and_retesting(self):
        self.modules[1]["depends_on"] = ["m1"]
        for item in self.modules:
            item["tests"] = [module_check(item["id"])]
        data = self.execute()
        self.assertEqual(data["phase"], "complete")
        self.assertEqual((data["peak_workers"], data["turns"]), (1, 4))
        receipts = summaries(Journal(self.root, 1))
        self.assertEqual(receipts["m1"]["report"], {
            "summary": "handoff-marker-m1", "evidence": "[redacted]", "risks": "[redacted]"})
        self.assertEqual(data["review"]["head"], data["head"])
        self.assertEqual(data["review"]["verdict"], "approve")
        roles, paths, previous, prompts = zip(*self.agent.turns)
        self.assertEqual(roles, ("intake", "m1", "m2", "review"))
        self.assertEqual(previous, (None,) * 4)
        sessions = set(data["sessions"].values())
        self.assertEqual(len(sessions), 4)
        for prompt in prompts:
            self.assertNotIn("argv-canary", prompt)
            self.assertNotIn("private-canary", prompt)
            for tid in sessions:
                self.assertNotIn(tid, prompt)
        self.assertIn(CONTEXT, prompts[1])
        self.assertIn(CONTEXT, prompts[2])
        self.assertNotIn('"m2.py"', prompts[1])
        self.assertNotIn('"m1.py"', prompts[2])
        self.assertNotIn("handoff-marker", prompts[1])
        self.assertIn("handoff-marker-m1", prompts[2])
        self.assertNotIn("handoff-marker", prompts[3])
        self.assertIn("diff --git", prompts[3])
        self.assertIn(data["head"], prompts[3])
        parent, first, second, _ = paths
        self.assertEqual(len({parent, first, second}), 3)
        self.assertTrue((second / "m1.py").is_file())
        self.assertFalse((first / "m2.py").exists())
        one, two = module_check("m1"), module_check("m2")
        self.assertEqual(self.checks[:2], [(first, one), (second, two)])
        self.assertCountEqual(self.checks[2:], [(parent, one), (parent, two), (parent, TEST)])
        self.assertEqual(data["passed"], 3)
        self.assertEqual(len(data["test_evidence"]["checks"]), 3)

    def test_failed_parallel_wave_has_no_integration_review_or_blind_replay(self):
        self.agent.barrier = threading.Barrier(2, timeout=30)
        with self.assertRaises(RuntimeError):
            self.execute()
        turns = self.agent.turns.copy()
        self.assertCountEqual([t[0] for t in turns], ["intake", "m1", "m2"])
        self.assertFalse(self.agent.barrier.broken)
        self.assertEqual(self.agent.metrics()["workspaces"], 2)
        data = Journal(self.root, 1).data
        self.assertEqual(len(set(data["sessions"].values())), 3)
        self.assertEqual(data["phase"], "module_wave")
        self.assertNotIn("integrating", [phase for phase, _ in data["history"]])
        self.assertEqual(data["receipts"], {})
        self.assertNotIn("review", data)
        self.assertNotIn("head", data)
        self.assertFalse(self.checks)
        parent = turns[0][1]
        repo = Repo(parent, str(self.origin), "main")
        self.assertEqual(repo._run("rev-parse", "HEAD"), self.base)
        self.assertFalse((parent / "m1.py").exists())
        self.assertFalse((parent / "m2.py").exists())
        with self.assertRaises(RuntimeError):
            self.execute(recover=True)
        self.assertEqual(self.agent.turns, turns)


class DispatchTests(unittest.TestCase):
    def test_capacity_rises_during_wave_and_heavy_job_runs_alone(self):
        running = threading.Event()
        rendezvous = threading.Barrier(2, timeout=10)
        completed = set()
        lock = threading.Lock()

        def launch(name, cancel):
            if name != "heavy":
                running.set()
                rendezvous.wait()
                with lock:
                    completed.add(name)
            else:
                with lock:
                    self.assertEqual(completed, {"a", "b"})
            return name

        def capacity(pool):
            return 2 if running.is_set() else 1

        modules = {"a": {}, "heavy": {"weight": 3}, "b": {}}
        with patch("batchrelay.resources._capacity", side_effect=capacity):
            result, peak = _dispatch({"max_agents": 4}, list(modules), modules, 4, 1,
                                     lambda: None, launch)
        self.assertEqual(peak, 2)
        self.assertEqual(result, {name: name for name in modules})


if __name__ == "__main__":
    unittest.main()
