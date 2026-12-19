"""Admission and recovery cases at the boundary between two batches."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from batchrelay.pipeline import Pipeline, _duration, campaign
from batchrelay.resources import policy
from batchrelay.state import Journal


class PipelineBudget(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(StringIO()))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.task = {"modules": [{"id": name} for name in ("context", "metrics", "other")]}
        self.policy = dict(first=1, minutes=1, digest="p", tasks=[{}, self.task], pipeline={},
                           pool=policy(dict(max_agents=4, cpu_limit_percent=0, memory_per_weight_mib=0)))
        self.engine = SimpleNamespace(root=self.root, p=self.policy, is_paos=False)
        self.ahead = self.enterContext(campaign(self.engine, 2))
        self.job = dict(batch=2, base="a"*40)

    def draft(self, name):
        return Journal(self.root, f"early-2-{name}")

    def test_parallel_work_shares_wall_time_restart_preserves_spent_time(self):
        with patch("time.time", return_value=100):
            first = self.draft("context")
            self.ahead._claim(first, self.job)
        with patch("time.time", return_value=115):
            second = self.draft("metrics")
            self.ahead._claim(second, self.job)
        self.assertEqual(first.data["deadline"], second.data["deadline"])
        first.mark("checked", finished=120.0, turns=1)
        second.mark("checked", finished=140.0, turns=1)
        with patch("time.time", return_value=300):
            third = self.draft("other")
            restarted = Pipeline(self.engine, 2)
            self.addCleanup(restarted.executor.shutdown)
            restarted._claim(third, self.job)
            self.assertEqual(third.data["deadline"], 320)
        with patch("time.time", return_value=321), self.assertRaisesRegex(RuntimeError, "deadline"):
            third.check()
        third.mark("failed", finished=321)
        with self.assertRaisesRegex(RuntimeError, "exhausted"):
            self.ahead.intake(2)

    def test_overrun_refuses_next_module_before_dispatch(self):
        with patch("time.time", return_value=100):
            first = self.draft("context")
            self.ahead._claim(first, self.job)
        first.mark("checked", finished=160)
        with self.assertRaisesRegex(RuntimeError, "exhausted"):
            self.ahead._claim(self.draft("metrics"), self.job)
        self.assertFalse(self.draft("metrics").dir.exists())

    def test_prepared_payload_names_cannot_alias_state_or_metrics(self):
        for name in ("context", "metrics"):
            draft = self.draft(name)
            with patch("batchrelay.modules._worker", return_value=(None, None, {"ok": True})) as work:
                self.ahead._prepare(None, dict(id=name), json.dumps(self.job), draft, Event())
            target = work.call_args.kwargs["directory"] / name
            self.assertTrue(target.parent.is_dir())
            self.assertFalse(target.exists())

    def test_reduced_capacity_defers_without_debit(self):
        self.ahead.capacity.set_limit(1)
        draft = self.draft("context")
        result = self.ahead._prepare(None, dict(id="context"), json.dumps(self.job), draft, Event())
        self.assertIsNone(result)
        self.assertFalse(draft.dir.exists())

    def test_live_credits_are_consumed_once_and_restore_does_not_inherit_results(self):
        self.ahead.results[2, "metrics"] = "prepared"
        self.assertEqual(self.ahead.credit(2), 1)
        self.assertEqual(self.ahead.credit(1), 0)
        self.assertEqual(self.ahead.take(2, ["metrics"]), {"metrics": "prepared"})
        self.assertEqual(self.ahead.credit(2), 0)
        self.assertEqual(self.ahead.take(2, ["metrics"]), {})
        self.ahead.observe(SimpleNamespace(data={"pipeline": {"peak_slots": 3}}))
        self.assertEqual(self.ahead.peak, 3)

    def test_duration_union_and_mismatched_claim(self):
        self.assertEqual(_duration([(10, 20), (13, 19), (18, 30), (39, 60)], 43), 24)
        self.draft("context").claim(plan="other", target_batch=2, turns=1, deadline=100)
        with self.assertRaisesRegex(RuntimeError, "ledger"):
            self.ahead._claim(self.draft("other"), self.job)
