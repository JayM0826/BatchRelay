"""Offline checks for replaceable workers and a single durable session registry."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from batchrelay.context import Context, publishable
from batchrelay.state import Journal


class ContextTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.folder = self.root / "1" / "context"
        self.ctx = Context(self.folder)

    def claim(self, n=1):
        j = Journal(self.root, n)
        j.claim(deadline=time.time() + 60)
        return j

    def test_replacement_recovers_pinned_versions_without_session_or_chat(self):
        j = self.claim()
        j.bind("worker", "private-worker")
        base = self.ctx.put("assignment", {"project": "共享", "batch": 1})
        self.assertEqual(base, self.ctx.put("assignment", {"batch": 1, "project": "共享"}))
        original = {"summary": "added", "evidence": "test passed", "risks": "none"}
        report = dict(original, chat="private transcript", session="private-worker")
        ref = self.ctx.put("module-ui", publishable(report))
        j.update(assignment=base, ui=ref)
        later = self.ctx.put("module-ui", dict(original, summary="updated"))
        self.assertNotEqual(later, ref)

        recovered = Journal(self.root, 1)
        recovered.bind("replacement", "fresh-worker")
        ctx = Context(recovered.dir / "context")
        self.assertEqual(ctx.get("assignment", recovered.data["assignment"])["project"], "共享")
        self.assertEqual(ctx.get("module-ui", recovered.data["ui"]), original)
        self.assertEqual(ctx.get("module-ui", later)["summary"], "updated")
        self.assertNotIn("ui", recovered.summary())
        with self.assertRaises(RuntimeError):
            Context(self.root / "2" / "context").get("module-ui", ref)
        self.assertFalse((self.root / "2").exists())

    def test_digest_key_binding_and_no_repair_of_tampering(self):
        ref = self.ctx.put("module-ui", {"result": "ok"})
        file = self.folder / "module-ui" / (ref + ".json")
        self.assertEqual(hashlib.sha256(file.read_bytes()).hexdigest(), ref)
        other = self.folder / "integration"
        other.mkdir()
        (other / file.name).write_bytes(file.read_bytes())
        with self.assertRaisesRegex(RuntimeError, "key"):
            self.ctx.get("integration", ref)
        file.write_text("{}", "utf-8")
        with self.assertRaisesRegex(RuntimeError, "hash"):
            self.ctx.get("module-ui", ref)
        with self.assertRaisesRegex(RuntimeError, "hash"):
            self.ctx.put("module-ui", {"result": "ok"})
        self.assertEqual(file.read_text("utf-8"), "{}")

    def test_no_path_escape_or_unbounded_data(self):
        for key in ("", "../src", ".", r"a\b", "/root", "x:y", "CON", "nul", "LPT1", "x" * 97):
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                self.ctx.put(key, {})
        for ref in (None, "0" * 63, "A" * 64, "../../x", "0" * 64 + ".json"):
            with self.subTest(ref=ref), self.assertRaises(RuntimeError):
                self.ctx.get("assignment", ref)
        with self.assertRaises(RuntimeError):
            self.ctx.put("assignment", {"value": "a" * (1024 * 1024)})
        self.assertFalse(self.folder.exists())

    def test_refuse_linked_ancestor_even_after_successful_write(self):
        ref = self.ctx.put("assignment", {"batch": 1})
        moved = self.root / "elsewhere"
        self.folder.rename(moved)
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(moved), str(self.folder))
        else:
            self.folder.symlink_to(moved, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "Unsafe"):
            self.ctx.get("assignment", ref)
        with self.assertRaisesRegex(RuntimeError, "Unsafe"):
            self.ctx.put("other", {})
        self.assertFalse((moved / "other").exists())

    def test_only_bounded_report_fields_leave_a_worker(self):
        safe = publishable(dict(summary=" src/demo.py\n   ok ", evidence="x" * 3000,
                                risks="none", chat="private", session="private"))
        self.assertEqual(safe, dict(summary="src/demo.py ok", evidence="x" * 600, risks="none"))
        for value in ("token=sample", "ghp_example", "Bearer xyz", "API_KEY=private",
                      "password=abc", "user: hello\nassistant: answer", "密钥=私有",
                      '{"role": "user", "content": "private"}', "Basic bG9naW46cGFzcw==",
                      "019f35bc-abcd-abcd-abcd-000000000000", "thread_id: hidden",
                      r"C:\My Documents\file", r"\\server\user", "/home/me", ["private"]):
            with self.subTest(value=value):
                self.assertEqual(publishable({"summary": value})["summary"], "[redacted]")

    def test_eight_writers_same_and_distinct_versions_and_stale_journal_handles(self):
        j = self.claim()
        barrier = threading.Barrier(8)

        def worker(i):
            handle = Journal(self.root, 1) if i % 2 else j
            context = Context(self.folder)
            barrier.wait(timeout=10)
            common = context.put("assignment", {"batch": 1})
            version = context.put("integration", {"worker": i})
            handle.check()
            handle.bind(f"worker-{i}", f"session-{i}")
            handle.update(**{f"result_{i}": version})
            handle.mark(f"done-{i}")
            return common

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(len(set(pool.map(worker, range(8)))), 1)
        saved = Journal(self.root, 1).data
        self.assertEqual(len(saved["history"]), 9)
        self.assertEqual(len(saved["sessions"]), 8)
        for i in range(8):
            self.assertEqual(self.ctx.get("integration", saved[f"result_{i}"]), {"worker": i})
            self.assertEqual(saved["sessions"][f"worker-{i}"], f"session-{i}")
        self.assertEqual(len(list(self.folder.rglob("*.json"))), 9)
        self.assertFalse(list(self.root.rglob("*.pending")))

    def test_competing_session_claims_have_one_winner_even_across_batches(self):
        jobs = self.claim(), self.claim(2)
        barrier = threading.Barrier(8)

        def bind(i):
            barrier.wait(timeout=10)
            try:
                jobs[i % 2].bind(str(i), "shared")
            except RuntimeError as error:
                self.assertIn("already assigned", str(error))
                return False
            return True

        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(bind, range(8)))
        self.assertEqual(sum(results), 1)
        i = results.index(True)
        winner = Journal(self.root, 1 + i % 2)
        winner.bind(str(i), "shared")
        with self.assertRaisesRegex(RuntimeError, "Unexpected session"):
            winner.bind(str(i), "changed")
        self.assertEqual(winner.data["sessions"], {str(i): "shared"})

    def test_field_updates_cannot_subvert_phase_or_session_checks(self):
        j = self.claim()
        j.bind("worker", "stable")
        for field in ("history", "phase", "batch", "sessions"):
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, "Protected"):
                j.update(**{field: "overwritten"})
        with self.assertRaisesRegex(RuntimeError, "Protected"):
            j.mark("complete", sessions={})
        self.assertEqual(Journal(self.root, 1).data["sessions"], {"worker": "stable"})
        self.assertEqual(j.data["phase"], "claimed")

    def test_failed_writes_publish_neither_version_nor_journal_transition(self):
        j = self.claim()
        j.update(module_count=8)
        previous = json.loads(j.file.read_bytes())
        self.assertEqual(previous["phase"], "claimed")
        self.assertEqual(len(previous["history"]), 1)
        with patch("batchrelay.state.os.fsync", side_effect=OSError("disk full")):
            for call in (lambda: self.ctx.put("assignment", {}), lambda: j.mark("complete"),
                         lambda: j.bind("worker", "unused"), lambda: j.update(module_count=1)):
                with self.assertRaisesRegex(OSError, "disk full"):
                    call()
        self.assertEqual(j.data, previous)
        self.assertEqual(Journal(self.root, 1).data, previous)
        self.assertFalse(list(self.folder.rglob("*.json")))
        self.assertFalse(list(self.root.rglob("*.pending")))

    def test_bounded_replace_retries(self):
        j = self.claim()
        with patch("batchrelay.state.time.sleep"), \
                patch("batchrelay.state.os.replace", side_effect=PermissionError) as replace:
            with self.assertRaises(PermissionError):
                j.update(result=7)
            self.assertEqual(replace.call_count, 6 if os.name == "nt" else 1)
        self.assertNotIn("result", j.data)
        self.assertFalse(list(self.root.rglob("*.pending")))
        if os.name == "nt":
            original = os.replace

            def transient(src, dest):
                if replace.call_count == 1:
                    raise PermissionError
                original(src, dest)

            with patch("batchrelay.state.os.replace", side_effect=transient) as replace:
                j.update(result=8)
                self.assertEqual(replace.call_count, 2)
            self.assertEqual(Journal(self.root, 1).data["result"], 8)
