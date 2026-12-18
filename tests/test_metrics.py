"""From real coordinator boundaries through replay, local CLI and the history index."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from batchrelay import __main__ as app, history, metrics
from batchrelay.events import Recorder, read_events
from batchrelay.engine import Engine
from batchrelay.modules import _dispatch
from batchrelay.state import Journal, lock, save

if __package__:
    from .test_engine import Fixture
    from .test_revisions import RepairFixture
else:
    from test_engine import Fixture
    from test_revisions import RepairFixture


class BatchReports(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.f = Fixture(self.base)
        self.root = self.f.root

    def row(self):
        rows = history.rows(self.root)
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_single_writer_full_roundtrip_and_no_private_content(self):
        f = self.f
        f.policy["tasks"][0]["goal"] = "private-project-canary"
        f.policy["tests"][0].append("private-test-canary")
        f.agent.probe.return_value = "0.179.0+private-build-canary"
        f.run()
        first = self.row()
        self.assertEqual(first["status"], "complete")
        self.assertEqual(first["coverage"], "full")
        self.assertEqual(first["mode"], "production")
        self.assertEqual(first["codex_version"], "0.179.0")
        self.assertEqual(first["concurrency"]["peak_workers"], 1)
        self.assertEqual(first["concurrency"]["overlap_s"], 0)
        self.assertEqual(first["concurrency"]["avg_workers"], 1)
        self.assertTrue(first["quality"]["first_test_pass"])
        self.assertTrue(first["quality"]["first_review_pass"])
        self.assertEqual(first["quality"]["tests_passed"], 1)
        self.assertEqual(first["turns"], 3)
        self.assertIsNone(first["usage"]["input_tokens"])
        self.assertGreater(first["usage"]["prompt_bytes"], 0)
        self.assertAlmostEqual(sum(first["phase_s"].values()), first["elapsed_s"], places=4)
        folder = self.root / "metrics"
        before = (folder / "batch-006/events.jsonl").read_bytes()
        f.run(recover=True)
        metrics.rebuild(self.root)
        self.assertEqual(first, self.row())
        self.assertEqual(before, (folder / "batch-006/events.jsonl").read_bytes())
        for file in folder.rglob("*"):
            if file.is_file():
                raw = file.read_bytes()
                for secret in ("private-project-canary", "private-test-canary", "private-build-canary",
                               *f.journal()["sessions"].values()):
                    self.assertNotIn(secret.encode(), raw)

    def test_first_pass_and_repair_stats_survive_success(self):
        f = RepairFixture(self.base)
        f.run()
        row = self.row()
        self.assertFalse(row["quality"]["first_review_pass"])
        self.assertEqual(row["quality"]["reviews"], 2)
        self.assertEqual(row["quality"]["tests_passed"], 4)
        self.assertEqual(row["repairs"], 1)
        self.assertIn("repair", row["concurrency"]["role_s"])
        self.assertEqual(set(row["concurrency"]["worker_s"]), {"developer"})

    def test_recovery_adds_one_attempt_without_duplicating_work(self):
        f = self.f
        f.api.comment_once.side_effect = [RuntimeError("private-error-canary"), None, None]
        with self.assertRaisesRegex(RuntimeError, "private-error"):
            f.run()
        first = self.row()
        self.assertEqual(first["status"], "halted")
        self.assertEqual(first["coverage"], "full")
        self.assertEqual(first["stop_reason"], "error")
        f.run(recover=True)
        row = self.row()
        self.assertEqual(row["status"], "complete")
        self.assertEqual(row["recovery_count"], 1)
        self.assertEqual(row["concurrency"], first["concurrency"])
        self.assertEqual(row["turns"], first["turns"])
        self.assertNotIn("private-error", json.dumps(row))

    def test_recording_and_reporting_failure_cannot_change_delivery(self):
        real = os.open
        with (patch("batchrelay.events.os.open") as opening,
              redirect_stderr(StringIO()) as err):

            def selective(path, *args, **kwargs):
                if str(path).endswith("events.jsonl"):
                    raise PermissionError("private-path")
                return real(path, *args, **kwargs)

            opening.side_effect = selective
            self.f.run()
        self.assertEqual(self.f.journal()["phase"], "complete")
        self.assertEqual(self.row()["coverage"], "partial")
        self.assertNotIn("private-path", err.getvalue())
        with (patch.object(history, "publish", side_effect=OSError("private-disk-error")),
              redirect_stderr(StringIO()) as err):
            self.f.run(7)
        self.assertEqual(self.f.journal(7)["phase"], "complete")
        self.assertNotIn("private-disk-error", err.getvalue())
        metrics.rebuild(self.root)
        self.assertEqual([r["coverage"] for r in history.rows(self.root)], ["partial", "full"])

    def test_resumed_record_has_no_stale_halt_while_open(self):
        self.f.api.ci.return_value = False
        with self.assertRaises(RuntimeError):
            self.f.run()
        j = Journal(self.root, 6)
        recorder = Recorder(j.root / "metrics/batch-006", recover=True)
        recorder.emit("run", recovery=True, mode="production", version="0.3.0")
        row, _ = metrics.snapshot(j)
        self.assertEqual(row["status"], "incomplete")
        self.assertEqual(row["coverage"], "partial")
        self.assertIsNone(row["elapsed_s"])

    def test_checkpoint_only_integrator_does_not_extend_development(self):
        f = self.f
        engine = Engine(f.policy, f.root, f.api, f.agent, None)
        j = Journal(self.root, 6)
        self.root.mkdir()
        j.claim(plan="pinned", deadline=10**11, revisions=[{}])
        with metrics.record_batch(j, False, "production", "0.179.0"):
            engine.turn(j, f.checkout(j.dir / "src", "", "main"),
                        "integrator", "checkpoint", writable=True)
            j.mark("complete")
        c = self.row()["concurrency"]
        self.assertIn("integrator", c["role_s"])
        self.assertEqual(c["worker_s"], {})

    def test_observed_sibling_failure_prevents_new_dispatch(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        done = Event()
        seen = []
        submit = ThreadPoolExecutor.submit

        def track(pool, *args):
            future = submit(pool, *args)
            future.add_done_callback(lambda _: done.set())
            return future

        def admission(*args, **kwargs):
            if args[1]:
                self.assertTrue(done.wait(5))
            return 1

        def fail(name, cancel):
            seen.append(name)
            raise RuntimeError("failed module")

        jobs = {"a": {}, "b": {}}
        with (patch.object(ThreadPoolExecutor, "submit", track),
              patch("batchrelay.modules.available", side_effect=admission),
              self.assertRaisesRegex(RuntimeError, "failed module")):
            _dispatch({"max_agents": 2}, list(jobs), jobs, 3, 1, lambda: None, fail)
        self.assertEqual(seen, ["a"])

    def test_failed_suite_preserves_gate_and_reports_outcome(self):
        self.f.test.side_effect = RuntimeError("Sandboxed test timed out")
        with self.assertRaisesRegex(RuntimeError, "Sandboxed test timed out"):
            self.f.run()
        row = self.row()
        self.assertEqual(row["status"], "halted")
        self.assertEqual(row["stop_reason"], "timeout")
        self.assertFalse(row["quality"]["first_test_pass"])
        self.assertIsNone(row["quality"]["first_review_pass"])
        self.assertEqual(row["quality"]["tests_failed"], 1)
        self.f.api.pull.assert_not_called()

    def test_corrupt_or_missing_sidecar_never_claims_measured_concurrency(self):
        self.f.run()
        log = self.root / "metrics/batch-006/events.jsonl"
        for corrupt in (log.read_bytes()[:-5], b"", b'{"unknown":"private-canary"}\n'):
            log.write_bytes(corrupt)
            summary, timeline = metrics.snapshot(Journal(self.root, 6))
            self.assertEqual(summary["coverage"], "partial")
            self.assertIsNone(summary["concurrency"])
            self.assertIsNone(summary["quality"]["first_review_pass"])
            self.assertNotIn("private-canary", json.dumps([summary, timeline]))

    def test_dependency_width_and_critical_path_are_distinct_from_wave_size(self):
        deps = {"a": [], "b": [], "c": ["a"], "d": ["a"], "e": ["c", "d"]}
        spans = [dict(kind="module", module=m, start_s=0, end_s=i + 1, ok=True)
                 for i, m in enumerate(deps)]
        groups, maximum, dag = metrics._graph(deps, spans)
        self.assertEqual((groups, maximum, dag["max_width"]), (3, 2, 3))
        self.assertEqual(dag["critical_path_s"], 10)
        self.assertIsNone(metrics._graph(deps, spans[:-1])[2]["critical_path_s"])

    def test_usage_missing_zero_and_nested_counters(self):
        rows = [dict(kind="usage", input_tokens=21, cached_input_tokens=10, output_tokens=9),
                dict(kind="usage", input_tokens=0, output_tokens=2, reasoning_output_tokens=1)]
        result = metrics._usage(rows, 2)
        self.assertEqual((result["input_tokens"], result["output_tokens"]), (21, 11))
        self.assertIsNone(result["cached_input_tokens"])
        self.assertIsNone(result["reasoning_output_tokens"])
        self.assertIsNone(metrics._usage(rows, 3)["input_tokens"])

    def test_rejects_sensitive_module_suffixes(self):
        folder = self.base / "reports"
        with redirect_stderr(StringIO()):
            recorder = Recorder(folder)
            for module in ("ui-00112233-4455-6677-8899-aabbccddeeff", "x-ghp_private",
                           "module-sk-private", "task-1"):
                recorder.emit("ready", module=module, wave=1, weight=1)
            events, valid = read_events(folder)
        self.assertFalse(valid)
        self.assertEqual([e["module"] for e in events], ["task-1"])

    def test_offline_cli_rebuilds_legacy_with_no_claim_or_private_journal_field(self):
        root = self.base / "runs/owner/project"
        directory = root / "6"
        directory.mkdir(parents=True)
        journal = directory / "state.json"
        save(journal, dict(batch=6, phase="complete", started=0, history=[
            ["claimed", 0], ["private-canary", 1], ["handover", 15], ["complete", 19]],
            elapsed=15, peak_workers=2, passed=5, title="private-canary"))
        before = journal.read_bytes()
        plan = self.base / "plan.json"
        plan.write_text(json.dumps(dict(repo="owner/project", revision="a"*40, first=6,
            branch="main", tests=[["python", "-V"]], workflows=["ci.yml"],
            tasks=[dict(goal="private", allowed=["src/"])])), "utf-8")

        def invoke(command, *args):
            with (patch.object(app, "home", return_value=self.base),
                  patch.object(app, "resolve_codex", side_effect=AssertionError),
                  patch.object(app.GitHub, "_request", side_effect=AssertionError),
                  redirect_stdout(StringIO()) as out):
                app.cli([command, str(plan), *args])
            return json.loads(out.getvalue())

        self.assertEqual(invoke("history"), [])
        row = invoke("metrics")
        self.assertEqual(row["elapsed_s"], 19)
        self.assertEqual(row["coverage"], "legacy")
        self.assertIsNone(row["turns"])
        self.assertEqual(row["quality"]["candidate_groups"], 5)
        self.assertIsNone(row["concurrency"])
        self.assertNotIn("private-canary", json.dumps(row))
        self.assertEqual(invoke("history", "--rebuild", "--limit", "1"), [row])
        self.assertEqual(invoke("metrics", "--batch", "6"), row)
        self.assertTrue((root / "metrics/batch-006/report.html").is_file())
        self.assertFalse((root / "metrics/batch-006/events.jsonl").exists())
        self.assertEqual(journal.read_bytes(), before)
        with lock(root), self.assertRaises(RuntimeError):
            invoke("history", "--rebuild")
        with self.assertRaises(RuntimeError):
            invoke("metrics", "--batch", "7")
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            invoke("run", "--through", "6", "--rebuild")
