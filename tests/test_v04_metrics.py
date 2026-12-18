"""Offline observations for module work, early tests, GitHub polling and base changes."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from batchrelay import history, metrics, reports
from batchrelay.events import Recorder, read_events
from batchrelay.state import Journal


class DeliveryMetrics(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.j = Journal(self.root, 1)
        self.folder = self.root / "metrics" / "batch-001"
        self.enterContext(redirect_stdout(StringIO()))
        self.err = self.enterContext(redirect_stderr(StringIO()))

    def record(self, **fields):
        self.j.claim(deadline=10**11, **fields)
        return metrics.record_batch(self.j, False, "production", None)

    def summary(self):
        row, = history.rows(self.root)
        self.assertEqual(row["coverage"], "full")
        self.assertEqual(self.err.getvalue(), "")
        return row

    def test_interleaved_modules_keep_usage_and_output_bound_to_worker(self):
        with self.record(turns=3, dependencies={"core": [], "ui": []}, pool_limit=2):
            r = self.j.metrics
            with r.span("module", module="core", wave=1), r.span("module", module="ui", wave=1):
                with r.span("turn", role="worker", module="core", prompt_bytes=2048):
                    with r.span("turn", role="worker", module="ui", prompt_bytes=0):
                        r.emit("usage", role="worker", module="ui", input_tokens=0, output_tokens=3)
                    r.emit("usage", role="worker", module="core", input_tokens=123,
                           cached_input_tokens=21, output_tokens=45, reasoning_output_tokens=6)
                with r.span("test", scope="module", module="core", group=1):
                    pass
            for name in ("core", "ui"):
                with r.span("integrate", module=name, wave=1):
                    pass
            with r.span("turn", role="reviewer", prompt_bytes=12):
                r.emit("usage", role="reviewer", input_tokens=40, output_tokens=2)
            self.j.mark("complete")
        row = self.summary()
        self.assertEqual(row["usage"]["input_tokens"], 163)
        self.assertIsNone(row["usage"]["cached_input_tokens"])
        core, ui = (row["module_metrics"][name] for name in ("core", "ui"))
        self.assertEqual([core[k] for k in ("prompt_bytes", "input_tokens", "cached_input_tokens",
                                            "output_tokens", "reasoning_output_tokens")],
                         [2048, 123, 21, 45, 6])
        self.assertEqual(core["tests_passed"], 1)
        self.assertTrue(core["completed"] and core["integrated"])
        self.assertGreaterEqual(core["module_s"], core["worker_s"])
        self.assertEqual((ui["input_tokens"], ui["prompt_bytes"], ui["tests_passed"]), (0, 0, 0))
        self.assertIsNone(ui["cached_input_tokens"])
        self.assertIsNone(ui["test_s"])
        page = (self.folder / "report.html").read_text("utf-8")
        self.assertIn("模块产出与用量", page)
        self.assertIn("2,048", page)

    def test_no_missing_tokens_or_failed_work_are_reported_as_zero_success(self):
        with self.assertRaises(RuntimeError), self.record(turns=1):
            r = self.j.metrics
            with r.span("module", module="core"):
                with r.span("turn", role="worker", module="core"):
                    pass
                self.j.mark("module_wave", halt="RuntimeError")
                with r.span("test", scope="module", module="core", group=1):
                    raise RuntimeError("not-for-report")
        row = self.summary()
        core = row["module_metrics"]["core"]
        self.assertFalse(core["completed"])
        self.assertIsNone(core["integrated"])
        self.assertEqual((core["reported_turns"], core["tests_failed"]), (0, 1))
        for key in ("prompt_bytes", "input_tokens", "cached_input_tokens", "output_tokens"):
            self.assertIsNone(core[key])
        self.assertNotIn("not-for-report", json.dumps(row))

    def test_early_test_is_separate_and_reconciliation_counts_success_only(self):
        with self.record():
            r = self.j.metrics
            with self.assertRaises(ValueError), r.span("stage", stage="reconcile"):
                raise ValueError
            with r.span("stage", stage="reconcile"):
                r.emit("reconcile", changed=3)
            with self.assertRaises(ValueError), r.span("test", scope="early", group=1, attempt=1):
                raise ValueError
            with r.span("test", scope="early", group=1, attempt=2):
                pass
            with r.span("stage", stage="test_suite"):
                with r.span("test", scope="candidate", group=1, attempt=2):
                    pass
            self.j.mark("complete", passed=1)
        row = self.summary()
        early, base = row["early_tests"], row["reconciliations"]
        self.assertEqual((early["passed"], early["failed"]), (1, 1))
        self.assertGreaterEqual(early["elapsed_s"], 0)
        self.assertEqual((base["count"], base["attempts"], base["changed"]), (1, 2, 3))
        self.assertGreaterEqual(base["elapsed_s"], 0)
        self.assertTrue(row["quality"]["first_test_pass"])
        self.assertEqual(row["quality"]["candidate_groups"], 1)
        page = (self.folder / "report.html").read_text("utf-8")
        self.assertIn("基线调整", page)
        self.assertIn("早期测试", page)

    def test_ci_replaces_repeated_polls_across_recovery_and_keeps_reruns(self):
        push = {"event": "push", "run_id": 7654321, "attempt": 1}
        with self.assertRaises(RuntimeError), self.record():
            r = self.j.metrics
            r.emit("ci", **push, result="pending", queue_s=None, execution_s=None)
            self.j.mark("merged", halt="RuntimeError")
            raise RuntimeError
        missing = self.summary()["ci"]
        self.assertEqual(missing["pending"], 1)
        self.assertIsNone(missing["execution_s"])
        self.assertIsNone(missing["queue_s"])
        with metrics.record_batch(self.j, True, "production", None):
            r = self.j.metrics
            for _ in range(4):
                r.emit("ci", **push, result="failed", queue_s=3, execution_s=19.5)
            r.emit("ci", **dict(push, attempt=2), result="success", queue_s=None, execution_s=30)
            r.emit("ci", event="pull_request", run_id=7654322, attempt=1, result="success",
                   queue_s=0, execution_s=20)
            self.j.mark("complete", halt=None)
        original = self.summary()
        ci = original["ci"]
        self.assertEqual((ci["attempts"], ci["success"], ci["failed"], ci["pending"]), (3, 2, 1, 0))
        self.assertEqual((ci["queue_s"], ci["execution_s"]), (3, 69.5))
        self.assertEqual((ci["queue_samples"], ci["execution_samples"]), (2, 3))
        self.assertEqual(ci["by_event"]["push"]["execution_s"], 49.5)
        self.assertEqual(ci["by_event"]["pull_request"]["queue_s"], 0)
        metrics.rebuild(self.root)
        self.assertEqual(self.summary(), original)
        html = (self.folder / "report.html").read_text("utf-8")
        self.assertIn("CI 排队与执行", html)
        self.assertIn("69.5 s", html)
        self.assertNotIn("7654321", json.dumps(original) + html)

    def test_ci_allowlist_rejects_labels_nonfinite_times_and_invalid_identifiers(self):
        r = Recorder(self.folder)
        ci = dict(event="push", run_id=1, attempt=1, result="success")
        for bad in (dict(event="other"), dict(result="other"), dict(workflow="../private-path"),
                    dict(run_id=True), dict(attempt=0), dict(queue_s=float("inf")),
                    dict(execution_s=-1), dict(queue_s=True)):
            r.emit("ci", **(ci | bad))
        r.emit("reconcile", changed=False)
        r.emit("reconcile", changed=2, paths=["private-path"])
        r.emit("ci", **ci)
        rows, ok = read_events(self.folder)
        self.assertFalse(ok or r.complete)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("private-path", self.err.getvalue() + (self.folder / "events.jsonl").read_text())

    def test_legacy_partial_and_untrusted_reports(self):
        self.j.claim()
        self.j.mark("complete")
        legacy, _ = metrics.snapshot(self.j)
        r = Recorder(self.folder)
        r.emit("run", version="0.4.0", recovery=False)
        r.emit("ci", event="push", run_id=1, attempt=1, result="pending", queue_s=33)
        partial, _ = metrics.snapshot(self.j)
        for row in (legacy, partial):
            for key in ("module_metrics", "ci", "reconciliations", "early_tests"):
                self.assertIsNone(row[key])
        hostile = "private-path/<script>"
        evil = dict(coverage="full", module_metrics={hostile: {"completed": hostile}},
                    ci={"execution_s": hostile, "by_event": {hostile: {}}},
                    early_tests={"failed": hostile}, reconciliations={"changed": hostile})
        self.assertNotIn(hostile, reports.render(evil, {}, []) + reports.render_history([evil]))
