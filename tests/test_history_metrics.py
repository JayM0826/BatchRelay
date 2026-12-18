"""Offline snapshot failures, idempotency and concurrent read visibility."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from batchrelay import history


def record(batch, status="complete"):
    return {"batch": batch, "schema": 1, "version": "0.3.0", "status": status}


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "project #1"
        self.folder = self.root / "metrics"
        self.db = self.folder / "history.sqlite"
        self.batch = self.folder / "batch-005"
        self.reports = Mock()
        self.reports.render.side_effect = lambda s, t, r: f"批次 {s['batch']} {s['status']}"
        self.reports.render_history.side_effect = lambda rows: json.dumps(rows)
        self.enterContext(patch.dict(sys.modules, {"batchrelay.reports": self.reports}))

    def snapshot(self):
        return {p: p.read_bytes() for p in self.folder.rglob("*") if p.is_file()}

    def test_order_dedup_and_repository_isolation(self):
        self.assertEqual(history.rows(self.root), [])
        self.assertFalse(self.root.exists())
        expected = [record(i) for i in range(1, 34)]
        history.rebuild(self.root, [*reversed(expected), record(5, "halted")])
        previous = expected.copy()
        previous[4] = record(5, "halted")
        self.assertEqual(history.rows(self.root), previous[-30:])
        for _ in range(2):
            history.publish(self.root, record(5), {"spans": []})
        self.assertEqual(history.rows(self.root, 100), expected)
        self.assertEqual(history.rows(self.root, 2), expected[-2:])
        self.assertEqual(history.rows(self.root.parent / "other"), [])
        self.reports.render.assert_called_with(record(5), {"spans": []}, expected)
        self.reports.render_history.assert_called_with(expected)
        self.assertEqual((self.batch / "report.html").read_text("utf-8"), "批次 5 complete")
        self.assertEqual(json.loads((self.batch / "metrics.json").read_bytes()), record(5))
        self.assertEqual(json.loads((self.batch / "timeline.json").read_bytes()), {"spans": []})
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM batches").fetchone(), (33,))

    def test_corruption_requires_explicit_rebuild_without_touching_source_evidence(self):
        self.batch.mkdir(parents=True)
        journal = self.root / "5" / "state.json"
        journal.parent.mkdir()
        events = self.batch / "events.jsonl"
        journal.write_bytes(b"original journal")
        events.write_bytes(b"original events")
        self.db.write_bytes(b"damaged database")
        with self.assertRaisesRegex(RuntimeError, "Rebuild"):
            history.publish(self.root, record(5), {})
        self.assertEqual(self.db.read_bytes(), b"damaged database")
        history.rebuild(self.root, [record(5)])
        self.assertEqual(history.rows(self.root), [record(5)])
        self.assertFalse((self.batch / "report.html").exists())
        before = self.snapshot()
        history.write_batch(self.root, record(5), {}, [record(5)])
        after = self.snapshot()
        self.assertEqual({p: after[p] for p in before}, before)
        self.assertEqual(journal.read_bytes(), b"original journal")
        self.assertEqual(events.read_bytes(), b"original events")
        self.assertTrue((self.batch / "report.html").exists())
        history.rebuild(self.root, [])
        self.assertEqual(history.rows(self.root), [])

    def test_renderer_and_final_replace_failure_restore_old_snapshots(self):
        history.publish(self.root, record(5, "halted"), {"spans": []})
        old = self.snapshot()
        with patch.object(self.reports, "render_history", side_effect=ValueError):
            with self.assertRaises(ValueError):
                history.publish(self.root, record(5), {})
        self.assertEqual(self.snapshot(), old)
        replace = history._replace

        def fail_last(src, dst):
            if dst == self.db:
                raise OSError("disk failure")
            replace(src, dst)

        with patch.object(history, "_replace", fail_last):
            for batch in (5, 6):
                with self.assertRaises(OSError):
                    history.publish(self.root, record(batch), {})
                self.assertEqual(self.snapshot(), old)
            with self.assertRaises(OSError):
                history.rebuild(self.root, [record(6)])
            self.assertEqual(self.snapshot(), old)
            with self.assertRaises(OSError):
                history.rebuild_reports(self.root, [(record(5), {}), (record(6), {})])
            self.assertEqual(self.snapshot(), old)

    def test_reader_sees_complete_old_index_until_commit(self):
        history.rebuild(self.root, [record(1)])
        paused, resume = threading.Event(), threading.Event()
        replace = history._replace

        def hold_commit(src, dst):
            if dst == self.db:
                paused.set()
                self.assertTrue(resume.wait(10))
            replace(src, dst)

        with patch.object(history, "_replace", hold_commit), ThreadPoolExecutor(1) as worker:
            result = worker.submit(history.publish, self.root, record(5), {})
            try:
                self.assertTrue(paused.wait(10))
                self.assertEqual(history.rows(self.root), [record(1)])
            finally:
                resume.set()
            result.result()
        self.assertEqual(history.rows(self.root), [record(1), record(5)])

    def test_invalid_arguments_and_inconsistent_row(self):
        for value in (True, "5", -1, 0, 1.5):
            with self.assertRaises(ValueError):
                history.rows(self.root, value)
            with self.assertRaises(ValueError):
                history.publish(self.root, record(value), {})
        history.rebuild(self.root, [record(1)])
        with self.assertRaises(ValueError):
            history.publish(self.root, record(5), {"invalid": float("nan")})
        self.assertEqual(history.rows(self.root), [record(1)])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE batches SET batch=2")
        with self.assertRaisesRegex(RuntimeError, "Rebuild"):
            history.rows(self.root)
