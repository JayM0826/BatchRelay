"""Offline benchmark accounting and allowlisted production report export."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from batchrelay.analysis import concurrency_metrics
from benchmarks import trial


FILES = {"events.jsonl", "metrics.json", "timeline.json", "report.html"}


class TrialMetrics(unittest.TestCase):
    def test_worker_measurement_uses_pool_limit_and_keeps_legacy_fields(self):
        agent = trial.MeasuredAgent(None, 0)
        self.assertIsNone(agent.metrics()["overlap_ratio"])
        agent.workers.extend([(1, 3, Path("work-a"), "m1"), (2, 5, Path("work-b"), "m2")])
        agent.sessions.update(["private-a", "private-b"])
        agent.shared.add("m1")
        agent.readonly.add(Path("integration"))
        measured = agent.metrics(4)
        self.assertEqual(measured, {
            **concurrency_metrics([(1, 3, "m1"), (2, 5, "m2")], 4),
            "workspaces": 2, "sessions": 2, "shared_context_workers": 1,
            "separate_from_integrator": True,
        })
        self.assertEqual(measured["utilization"], 5 / 16)
        self.assertEqual(measured["overlap_ratio"], 1 / 4)
        self.assertNotIn("private", json.dumps(measured))

    def test_summary_excludes_failed_and_missing_measurements(self):
        runs = [
            dict(agents=1, elapsed_s=12, ok=True),
            dict(agents=2, elapsed_s=6, ok=True, utilization=0, avg_workers=1),
            dict(agents=2, elapsed_s=3, ok=False, utilization=1, avg_workers=2),
        ]
        table = trial.summary(runs, [1, 2])
        self.assertIsNone(table[1]["median_utilization"])
        self.assertEqual(table[2]["median_utilization"], 0)
        self.assertEqual(table[2]["completed"], 1)
        self.assertEqual(table[2]["attempted"], 2)
        self.assertEqual(table[2]["speedup_vs_1"], 2)
        self.assertEqual(table[2]["parallel_efficiency"], 1)
        self.assertIsNone(trial.summary(runs, [2])[2]["parallel_efficiency"])


class ReportExport(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.reports = self.root / "reports"
        self.output = self.root / "summary.json"
        self.enterContext(redirect_stdout(StringIO()))
        self.error = self.enterContext(redirect_stderr(StringIO()))
        self.enterContext(patch.object(trial, "resolve_codex", side_effect=AssertionError))
        self.enterContext(patch.object(trial, "Codex", side_effect=AssertionError))

    def invoke(self, *options):
        args = ["trial", "--output", str(self.output), "--report-dir", str(self.reports)]
        with patch.object(sys, "argv", [*args, *options]):
            return trial.main()

    def test_report_directory_must_be_new_and_absolute(self):
        with patch.object(trial, "seed") as seed:
            for directory in (self.root, Path("relative"), self.output):
                self.reports = directory
                with self.subTest(directory=directory), self.assertRaises(SystemExit):
                    self.invoke()
            seed.assert_not_called()

    def test_scripted_coordinator_exports_real_measurements(self):
        self.assertEqual(self.invoke("--agents", "1", "--modules", "1", "--delay", "0"), 0,
                         self.error.getvalue())
        index = json.loads(self.output.read_text("utf-8"))
        self.assertEqual(index["mode"], "scripted")
        run, = index["runs"]
        self.assertTrue(run["ok"] and run["report_saved"])
        self.assertEqual(run["mode"], "scripted")
        folder = self.reports / run["report_key"]
        self.assertEqual({file.name for file in folder.iterdir()}, FILES)
        metrics = json.loads((folder / "metrics.json").read_text("utf-8"))
        self.assertEqual((metrics["status"], metrics["coverage"], metrics["mode"]),
                         ("complete", "full", "scripted"))
        self.assertEqual(metrics["concurrency"]["peak_workers"], 1)
        self.assertEqual(metrics["turns"], 3)
        self.assertEqual(metrics["sessions"], run["sessions"])
        self.assertIsNone(metrics["usage"]["input_tokens"])
        for file in folder.iterdir():
            content = file.read_text("utf-8")
            self.assertNotIn(trial.CONTEXT, content)
            self.assertNotIn("relay-trial-", content)

    @staticmethod
    def fake_trial(root, fixture, limit, args, exe):
        source = root / "metrics" / "batch-001"
        source.mkdir(parents=True)
        for filename in FILES:
            (source / filename).write_bytes(filename.encode())
        (source / "state.json").write_bytes(b"private")
        (root / "plan.json").write_bytes(b"private")
        (root / "modules").mkdir()
        (root / "modules" / "report.html").write_bytes(b"private")
        return dict(mode="scripted", agents=limit, elapsed_s=limit, ok=True)

    def test_multiple_samples_export_only_known_files_without_overwrite(self):
        with patch.object(trial, "seed", return_value=(None, "0" * 40, [])), \
                patch.object(trial, "trial", side_effect=self.fake_trial):
            self.assertEqual(self.invoke("--agents", "1,2", "--repeat", "2"), 0)
        report = json.loads(self.output.read_text("utf-8"))
        self.assertEqual([(r["sample"], r["agents"]) for r in report["runs"]],
                         [(1, 1), (1, 2), (2, 2), (2, 1)])
        self.assertEqual(len(list(self.reports.iterdir())), 4)
        for run in report["runs"]:
            self.assertTrue(run["report_saved"])
            key = f"scripted-sample-{run['sample']:03d}-pool-{run['agents']}"
            self.assertEqual(run["report_key"], key)
            sample = self.reports / key
            self.assertEqual({f.name for f in sample.iterdir()}, FILES)
            for file in sample.iterdir():
                self.assertEqual(file.read_bytes(), file.name.encode())

    def test_disallow_link_to_private_file_even_under_allowed_name(self):
        self.fake_trial(self.root, None, 1, None, None)
        self.reports.mkdir()
        file = self.root / "metrics" / "batch-001" / "report.html"
        file.unlink()
        try:
            os.link(self.root / "plan.json", file)
        except OSError:
            self.skipTest("Hard links unavailable on this file system")
        with self.assertRaises(RuntimeError):
            trial.export_reports(self.root, self.reports, "live-sample-001-pool-1")
        self.assertEqual(list(self.reports.iterdir()), [])

    def test_missing_artifact_reports_failure_without_exposing_paths(self):
        result = dict(mode="scripted", agents=1, elapsed_s=2, ok=True)
        with patch.object(trial, "seed", return_value=(None, "0" * 40, [])), \
                patch.object(trial, "trial", return_value=result):
            self.assertEqual(self.invoke("--agents", "1"), 1)
        self.assertFalse(result["report_saved"])
        self.assertNotIn(str(self.root), self.error.getvalue())
        self.assertEqual(list(self.reports.iterdir()), [])
