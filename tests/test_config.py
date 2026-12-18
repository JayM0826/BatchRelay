import json
import tempfile
import unittest
from pathlib import Path

from batchrelay.config import parse
from batchrelay.paos import CHECKPOINTS
from batchrelay.state import Journal, lock


class Policy(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.file = self.root / "plan.json"
        self.plan = dict(repo="demo/demo", branch="main", first=1, revision="b"*40,
                         tests=[["python", "-V"]], workflows=["ci.yml"],
                         tasks=[{"goal": "sample", "allowed": ["example/"]}])

    def parse(self, **updates):
        self.file.write_text(json.dumps(self.plan | updates), "utf-8")
        return parse(self.file)

    def test_bounded(self):
        self.assertEqual(self.parse()["first"], 1)
        for change in (dict(first=True), dict(workflows=[]), dict(tests=[]), dict(tasks=[]),
                       dict(tasks=self.plan["tasks"]*9), dict(minutes=0), dict(adapter="paos"),
                       dict(tasks=[dict(goal="x", allowed=["../outside"])]), dict(grant=True)):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.parse(**change)

    def test_no_in_repo_policy(self):
        (self.root / ".git").mkdir()
        with self.assertRaises(RuntimeError):
            self.parse()

    def test_each_paos_task_needs_explicit_checkpoint_permissions(self):
        self.plan.update(repo="JayM0826/PAOS", adapter="paos", tests=[])
        legacy = dict(goal="legacy", allowed=["src/", *CHECKPOINTS])
        modular = legacy | {"modules": [dict(id="one", goal="edit", allowed=["src/"])]}
        self.assertEqual(self.parse(tasks=[legacy, modular])["tasks"], [legacy, modular])
        for index in (0, 1):
            for name in CHECKPOINTS:
                tasks = [legacy.copy(), modular.copy()]
                # Parent scopes and case aliases cannot grant checkpoint permission.
                tasks[index]["allowed"] = [p for p in legacy["allowed"] if p != name]
                tasks[index]["allowed"].extend(["management/", name.lower()])
                with self.subTest(index=index, missing=name), self.assertRaisesRegex(
                        RuntimeError, "checkpoint"):
                    self.parse(tasks=tasks)

    def test_summary_keeps_sessions_and_reports_private(self):
        journal = Journal(self.root, 1)
        journal.claim()
        journal.bind("worker", "private-session")
        report = {"summary": "private-summary", "evidence": "private-evidence"}
        journal.mark("reported", issue=7, pr=8, report=report)

        restored = Journal(self.root, 1)
        self.assertEqual(restored.data["sessions"], {"worker": "private-session"})
        self.assertEqual(restored.data["report"], report)
        summary = restored.summary()
        self.assertEqual(summary["issue"], 7)
        self.assertEqual(summary["pr"], 8)
        for value in ("private-session", *report.values()):
            self.assertNotIn(value, json.dumps(summary))

    def test_lock_and_claim(self):
        with lock(self.root):
            with self.assertRaises(RuntimeError), lock(self.root):
                self.fail("duplicate coordinator")
            Journal(self.root, 1).claim(base="a"*40, deadline=1)
        with lock(self.root):
            with self.assertRaises(RuntimeError):
                Journal(self.root, 1).claim(base="b"*40)
            with self.assertRaisesRegex(RuntimeError, "deadline"):
                Journal(self.root, 1).check()
