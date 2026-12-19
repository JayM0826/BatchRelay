"""Verify sandbox scheduling, cancellation and evidence without running any CLI."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock, get_ident
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from batchrelay import checks, resources
from batchrelay.events import Recorder, read_events
from batchrelay.testgate import run_groups, validate_groups, validate_policy


class PolicyTests(unittest.TestCase):
    def test_normalize_without_aliases_and_validate_against_each_batch(self):
        self.assertEqual(validate_policy({}), dict(workers=1, parallel_groups=[], early=[]))
        settings = {"workers": 8, "parallel_groups": [[3, 1], [4, 2]], "early": [3, 1]}
        normalized = validate_policy(settings)
        settings["parallel_groups"][0].clear()
        settings["early"].clear()
        self.assertEqual(normalized, dict(workers=8, parallel_groups=[[1, 3], [2, 4]], early=[1, 3]))
        validate_groups(normalized, 4)
        for policy in (normalized, {"early": [4]}):
            with self.assertRaises(RuntimeError):
                validate_groups(policy, 3)

    def test_reject_malformed_or_ambiguous_groups(self):
        invalid = [None, [], {"unknown": 1}]
        invalid += [{"workers": v} for v in (True, 0, 9, "2", 2.0)]
        invalid += [{"early": v} for v in (None, 1, [0], [-1], [1, 1], [True], [1.0], [[1]])]
        invalid += [{"parallel_groups": v} for v in (
            1, [1], [[]], [[1]], [[1, 1]], [[1, True]], [[1, 0]], [[1, 2], [2, 3]])]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                validate_policy(value)

    def test_prioritization_is_explicit_and_integer_only(self):
        self.assertEqual(resources.policy({}).get("prioritize", 0), 0)
        for value in (0, 1):
            self.assertEqual(resources.policy({"prioritize": value})["prioritize"], value)
        for value in (-1, 2, False, True, None, "1", 1.0):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                resources.policy({"prioritize": value})


class TestGate(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(StringIO()))
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.folder = root / "metrics"
        self.j = SimpleNamespace(n=1, data={"head": "a" * 40}, check=lambda: None,
                                 metrics=Recorder(self.folder))
        self.repo = SimpleNamespace(path=root / "checkout", assert_clean=Mock())
        self.repo.path.mkdir()
        self.p = {"test_seconds": 10}
        self.engine = SimpleNamespace(p=self.p, exe="codex", test=Mock())

    def gate(self, count, **options):
        commands = [["python", "private-canary", str(i)] for i in range(1, count + 1)]
        return run_groups(self.engine, self.j, self.repo, commands, **options)

    def ends(self):
        rows, complete = read_events(self.folder)
        self.assertTrue(complete and self.j.metrics.complete)
        self.assertNotIn("private-canary", json.dumps(rows))
        return [e for e in rows if e["kind"] == "test_end"]

    def test_default_and_implicit_barriers_stay_serial(self):
        visits = []
        self.engine.test = lambda exe, path, cmd, check, timeout: visits.append((get_ident(), cmd[-1]))
        for settings in ({}, {"workers": 8}, {"workers": 2, "parallel_groups": [[1, 3]]}):
            visits.clear()
            self.p["test_policy"] = settings
            self.assertEqual(self.gate(3), [1, 2, 3])
            self.assertEqual(visits, [(get_ident(), str(i)) for i in range(1, 4)])

    def test_parallel_calls_use_real_private_scratch_and_respect_barriers(self):
        self.p["test_policy"] = {"workers": 8, "parallel_groups": [[1, 2], [4, 5]]}
        if checks._WINDOWS:
            self.p["test_policy"]["read_only"] = [1, 2, 4, 5]
        self.engine.test = checks.run_test
        rendezvous = Barrier(2, timeout=10)
        completed = set()
        roots = set()
        lock = Lock()

        def inspect(args, path, env, check, timeout):
            check()
            group = int(args[-1])
            scratch = Path(env["TMP"])
            with lock:
                self.assertEqual(path, self.repo.path)
                self.assertFalse(scratch.is_relative_to(path))
                self.assertTrue(scratch.is_dir())
                self.assertNotIn(scratch, roots)
                roots.add(scratch)
                if group == 3:
                    self.assertEqual(completed, {1, 2})
                elif group > 3:
                    self.assertIn(3, completed)
            if group != 3:
                rendezvous.wait()
            with lock:
                completed.add(group)

        with patch.object(checks, "_run", side_effect=inspect):
            self.assertEqual(self.gate(5), [1, 2, 3, 4, 5])
        self.assertEqual(len(roots), 5)
        self.assertFalse(any(p.exists() for p in roots))
        self.assertCountEqual([e["group"] for e in self.ends()], range(1, 6))

    def test_peak_bounded_by_workers_pool_and_brief(self):
        ids = list(range(1, 9))
        self.p["adapter"] = "paos"
        for workers, pool, effective in ((8, 8, 8), (2, 8, 8), (8, 2, 8), (8, 8, 2), (8, 8, None)):
            limit = min(workers, pool, effective or 1)
            self.p.update(pool={"max_agents": pool},
                          test_policy={"workers": workers, "parallel_groups": [ids]})
            self.j.data.pop("pool_limit", None)
            if effective is not None:
                self.j.data["pool_limit"] = effective
            barrier = Barrier(limit, timeout=10)
            active = peak = 0
            lock = Lock()

            def work(*args):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                barrier.wait()
                with lock:
                    active -= 1

            self.engine.test = work
            self.assertEqual(self.gate(8), ids)
            self.assertEqual(peak, limit)

    def test_early_indices_do_not_reduce_candidate_or_repair_coverage(self):
        self.p["test_policy"] = {"early": [3, 1]}
        self.assertEqual(self.gate(3, scope="early", indices=[3], head="b" * 40), [3])
        self.assertEqual(self.gate(3, scope="early"), [1, 3])
        self.assertEqual(self.gate(3), [1, 2, 3])
        self.j.data["head"] = "c" * 40
        self.assertEqual(self.gate(3, attempt=2), [1, 2, 3])
        self.assertEqual([(e["scope"], e["group"], e["attempt"]) for e in self.ends()],
                         [("early", i, 1) for i in (3, 1, 3)] +
                         [("candidate", i, n) for n in (1, 2) for i in range(1, 4)])
        self.repo.assert_clean.assert_any_call("b" * 40)
        self.repo.assert_clean.assert_called_with("c" * 40)

    def test_unapproved_subset_or_wrong_candidate_never_runs(self):
        self.p["test_policy"] = {"early": [2]}
        for options in ({"scope": "other"}, {"attempt": True}, {"scope": "early", "indices": [3]},
                        {"indices": []}, {"indices": [1, 2]}, {"head": "b" * 40}):
            with self.subTest(options=options), self.assertRaises(RuntimeError):
                self.gate(3, **options)
        self.engine.test.assert_not_called()

    def test_missing_worker_results_cannot_be_reported_as_passed(self):
        self.p["test_policy"] = {"workers": 2, "parallel_groups": [[1, 2]]}
        with (patch("batchrelay.testgate._parallel"),
              self.assertRaisesRegex(RuntimeError, "Incomplete local test")):
            self.gate(2)
        self.engine.test.assert_not_called()

    def test_explicit_early_indices_can_include_only_this_batch_acceptance(self):
        first = ["python", "private-canary", "1"]
        second = ["python", "private-canary", "2"]
        self.j.n = 8
        self.p.update(first=7, tasks=[{"modules": [{"acceptance": [first]}]},
                                      {"modules": [{"tests": [first], "acceptance": [second]}]}])
        self.assertEqual(self.gate(3, scope="early"), [])
        self.assertEqual(self.gate(3, scope="early", indices=[2]), [2])
        for indices in ([1], [2, 4]):
            with self.assertRaises(RuntimeError):
                self.gate(3, scope="early", indices=indices)
        self.p["test_policy"] = {"early": [3]}
        self.assertEqual(self.gate(3, scope="early", indices=[3, 2]), [2, 3])
        self.assertEqual(self.gate(3), [1, 2, 3])

    def test_failure_stops_refill_and_cancels_running_sibling(self):
        self.p["test_policy"] = {"workers": 2, "parallel_groups": [[1, 2, 3, 4]]}
        started = Barrier(2, timeout=10)
        stopped = Event()

        def work(exe, path, cmd, check, timeout):
            self.assertIn(cmd[-1], ("1", "2"))
            started.wait()
            if cmd[-1] == "1":
                raise RuntimeError("private-canary")
            deadline = time.monotonic() + 5
            try:
                while time.monotonic() < deadline:
                    check()
                    time.sleep(.01)
                self.fail("running sibling was not interrupted")
            finally:
                stopped.set()

        self.engine.test = work
        with self.assertRaisesRegex(RuntimeError, "private-canary"):
            self.gate(5)
        self.assertTrue(stopped.is_set())
        self.assertCountEqual([(e["group"], e["ok"]) for e in self.ends()], [(1, False), (2, False)])

    def test_dirty_revision_rejected_before_and_after_execution(self):
        self.repo.assert_clean.side_effect = RuntimeError("dirty")
        with self.assertRaisesRegex(RuntimeError, "dirty"):
            self.gate(2)
        self.engine.test.assert_not_called()
        self.repo.assert_clean.side_effect = [None, RuntimeError("dirty"), None]
        with self.assertRaisesRegex(RuntimeError, "dirty"):
            self.gate(2)
        self.engine.test.assert_called_once()
        self.assertEqual([e["ok"] for e in self.ends()], [False])
