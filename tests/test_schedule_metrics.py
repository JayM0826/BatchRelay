"""Exercise production scheduling observations without a Codex or Git process."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from batchrelay import modules, resources
from batchrelay.analysis import analyze
from batchrelay.context import Context
from batchrelay.events import Recorder, read_events
from batchrelay.state import Journal


FIXED = dict(max_agents=2, cpu_limit_percent=0, memory_per_weight_mib=0)


class Decisions(unittest.TestCase):
    def test_budget_pool_and_weight_skip_probes(self):
        sample = {"free_mib": 999}
        with patch.object(resources, "_capacity") as probe:
            for active, turns, reason in (([], 1, "budget"), ([1, 1], 2, "pool"), ([2], 2, "weight")):
                self.assertEqual(resources.available({"max_agents": 2}, active, turns, 1,
                                                     sample=sample), 0)
                self.assertEqual(sample, {"reason": reason})
            probe.assert_not_called()

    def test_capture_original_probes_once_per_decision(self):
        sample = {}
        with (patch.object(resources.os, "sched_getaffinity", create=True, return_value={0, 1}),
              patch.object(resources, "_load_percent", side_effect=[95., 35., 32., OSError()]) as cpu,
              patch.object(resources, "_free_mib", side_effect=[900, 1600]) as ram):
            for free, expected in [(0, {"reason": "cpu", "cpu_percent": 95.}),
                                   (0, {"reason": "memory", "cpu_percent": 35., "free_mib": 900}),
                                   (1, {"reason": "available", "cpu_percent": 32., "free_mib": 1600}),
                                   (0, {"reason": "probe"})]:
                self.assertEqual(resources.available({}, [1], 3, 1, sample=sample), free)
                self.assertEqual(sample, expected)
            self.assertEqual((cpu.call_count, ram.call_count), (4, 2))

    def test_sensor_only_changes_throttled_but_wait_transitions_immediate(self):
        recorder = Mock()
        log = modules._CapacityLog(recorder, 1)
        with patch.object(modules.time, "monotonic", side_effect=[0, 1, 5, 15, 16, 17]):
            for level in (90, 95, 99, 99):
                log.record(1, 1, 0, {"reason": "cpu", "cpu_percent": level})
            log.record(1, 1, 0, {"reason": "memory", "free_mib": 610})
            log.record(0, 1, 1, {"reason": "available"})
        emitted = [call.kwargs for call in recorder.emit.call_args_list]
        self.assertEqual([e["reason"] for e in emitted], ["cpu", "cpu", "memory", "available"])
        self.assertEqual([e["cpu_percent"] for e in emitted[:2]], [90, 99])


class ScheduleEvents(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / "metrics" / "batch-001"
        self.recorder = Recorder(self.folder)

    def events(self):
        rows, complete = read_events(self.folder)
        self.assertTrue(self.recorder.complete and complete)
        self.assertNotIn("private-canary", json.dumps(rows))
        return rows

    def test_wait_when_weight_cannot_fit_and_no_wait_after_last_dispatch(self):
        jobs = {"tiny": {}, "large": {"weight": 3}}
        result, peak = modules._dispatch(FIXED, list(jobs), jobs, 3, 1, lambda: None,
                                         lambda name, cancel: name, metrics=self.recorder, wave=2)
        self.assertEqual((list(result), peak), (list(jobs), 1))
        rows = self.events()
        self.assertTrue(all(e["wave"] == 2 for e in rows))
        self.assertEqual([e["kind"] for e in rows], ["ready", "ready", "capacity", "dispatch",
                                                     "capacity", "capacity", "dispatch"])
        self.assertEqual([(e["active"], e["queued"], e["capacity"], e["reason"])
                          for e in rows if e["kind"] == "capacity"],
                         [(0, 2, 2, "available"), (1, 1, 1, "weight"), (0, 1, 2, "available")])
        sched = analyze(rows, 2)[1]["scheduling"]
        self.assertEqual(set(sched["wait_s"]), {"weight"})
        self.assertEqual(set(sched["queue_s"]), set(jobs))
        self.assertEqual(sched["peak_slots"], 1)

    def test_no_turn_no_dispatch(self):
        launch = Mock()
        with self.assertRaisesRegex(RuntimeError, "turn budget"):
            modules._dispatch(FIXED, ["a"], {"a": {}}, 2, 2, lambda: None, launch,
                              metrics=self.recorder)
        launch.assert_not_called()
        self.assertEqual(self.events()[-1]["reason"], "budget")

    def develop(self, failure=None):
        j = Journal(self.root, 1)
        j.metrics = self.recorder
        task = {"goal": "Build two modules", "allowed": ["one", "two"], "modules": [
            {"id": "one", "goal": "Build one", "allowed": ["one"], "tests": [["private-canary"]]},
            {"id": "two", "goal": "Build two", "allowed": ["two"], "depends_on": ["one"]}]}
        engine = SimpleNamespace(p={"pool": resources.policy(FIXED), "test_seconds": 1},
                                 is_paos=False, guard=Mock(), exe=None, test=Mock(side_effect=failure),
                                 writer=Mock(return_value={"status": "ready", "summary": "private-canary"}))
        with (redirect_stdout(StringIO()), patch.object(modules, "module_repo") as clone,
              patch.object(modules, "integrate", return_value="b" * 40)):
            j.claim(base="a" * 40, turns=1, deadline=time.time() + 60)
            ref = Context(j.dir / "context").put("assignment", {"task": task, "brief": {}})
            j.update(assignment_ref=ref)
            clone.return_value = SimpleNamespace(path=self.root, assert_clean=Mock(),
                                                 commit=Mock(return_value="c" * 40))
            modules.develop_modules(engine, j, object(), task)

    def test_module_lifecycle_and_dependency_wave_order(self):
        self.develop()
        rows = self.events()
        expected = ["ready", "dispatch", "module_start", "prepare_start", "prepare_end",
                    "module_end", "integrate_start", "integrate_end"]
        self.assertEqual([e["kind"] for e in rows if "module" in e],
                         expected[:5] + ["test_start", "test_end"] + expected[5:] + expected)
        self.assertTrue(all(e.get("ok", True) for e in rows))
        self.assertEqual([(e["module"], e["wave"]) for e in rows if e["kind"] == "ready"],
                         [("one", 1), ("two", 2)])
        test = next(e for e in rows if e["kind"] == "test_start")
        self.assertEqual((test["scope"], test["module"], test["group"]), ("module", "one", 1))

    def test_failed_module_check_closes_both_spans_and_prevents_integration(self):
        with self.assertRaisesRegex(RuntimeError, "private-canary"):
            self.develop(RuntimeError("private-canary"))
        rows = self.events()
        self.assertEqual([e["kind"] for e in rows if e.get("ok") is False],
                         ["test_end", "module_end"])
        self.assertNotIn("integrate_start", [e["kind"] for e in rows])
