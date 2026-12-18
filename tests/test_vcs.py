"""Exercise Git gates against real, isolated repositories with no network."""

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from batchrelay.vcs import Repo, _safe_path


def git(path, *args):
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Test",
         "-c", "user.email=test@localhost.invalid", "-c", "commit.gpgSign=false",
         "-c", "core.autocrlf=false", *args], cwd=path,
        stderr=subprocess.PIPE).decode("utf-8").strip()


class TestRepo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name).resolve()
        cls.remote = cls.root / "remote.git"
        git(cls.root, "init", "--bare", str(cls.remote))
        git(cls.remote, "symbolic-ref", "HEAD", "refs/heads/main")
        seed = cls.root / "seed"
        git(cls.root, "init", str(seed))
        git(seed, "symbolic-ref", "HEAD", "refs/heads/main")
        (seed / "file").write_bytes(b"initial\n")
        git(seed, "add", "file")
        git(seed, "commit", "-m", "initial")
        git(seed, "push", str(cls.remote), "main")
        cls.base = git(seed, "rev-parse", "HEAD")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name) / "work"
        self.repo = Repo(self.work, str(self.remote), "main")

    def test_draft_recovery(self):
        r = self.repo
        r.clone(self.base)
        r.start("batch/test")
        (self.work / "draft").write_bytes(b"test")
        ref = Repo(self.work.parent / "reference", str(self.remote), "main")
        ref.clone(self.base)
        def check(allowed):
            draft = Repo(self.work, str(self.remote), "main")
            draft.reopen(ref, "batch/test", self.base, allowed)
        with self.assertRaisesRegex(RuntimeError, "scope"):
            check(["other"])
        check(["draft"])
        git(self.work, "config", "test.modified", "1")
        with self.assertRaisesRegex(RuntimeError, "configuration"):
            check(["draft"])

    def test_delivery(self):
        r = self.repo
        r.clone(self.base)
        self.assertEqual(["file"], r.previous(self.base))
        r.start("batch/test")
        (self.work / "file").write_bytes(b"updated\n")
        (self.work / "docs").mkdir()
        (self.work / "docs" / "例 [abc]").write_bytes(b"test\n")
        (self.work / "notes").write_bytes(b"checkpoint\n")
        first = r.commit("work", ["file", "docs/"], ("notes",))
        head = r.commit("checkpoint", ["notes"])
        self.assertEqual(["notes"], r.paths(first, head))
        self.assertEqual({"notes", "file", "docs/例 [abc]"}, set(r.paths(self.base, head)))
        r.push(head)
        with self.assertRaises(RuntimeError):
            r.push(head)
        tree = git(self.remote, "rev-parse", "main^{tree}")
        bad = git(self.remote, "commit-tree", tree, "-p", self.base, "-p", head, "-m", "bad")
        git(self.remote, "update-ref", "refs/pull/7/merge", bad)
        with self.assertRaisesRegex(RuntimeError, "tree"):
            r.verify_pr(7, self.base, head)
        tree = git(self.remote, "rev-parse", head + "^{tree}")
        merge = git(self.remote, "commit-tree", tree, "-p", self.base, "-p", head, "-m", "merge")
        git(self.remote, "update-ref", "refs/pull/7/merge", merge)
        self.assertEqual(merge, r.verify_pr(7, self.base, head))
        git(self.remote, "update-ref", "refs/heads/main", merge)
        self.addCleanup(git, self.remote, "update-ref", "refs/heads/main", self.base)
        r.verify_merged(merge, self.base, head)
        r.assert_clean(merge)
        self.assertEqual(set(r.paths(self.base, head)), set(r.previous(merge)))
        self.assertEqual("main", git(self.work, "symbolic-ref", "--short", "HEAD"))
        restored = Repo(self.work.parent / "recovered", str(self.remote), "main")
        restored.recover("batch/test", head)
        restored.verify_merged(merge, self.base, head)
        restored.assert_clean(merge)

    def test_dirty_and_malicious_changes(self):
        r = self.repo
        r.clone(self.base)
        with self.assertRaises(RuntimeError):
            r.commit("work", ["file"])
        r.start("security")
        (self.work / ".git/info/exclude").write_bytes(b"*.ignored\n")
        ignored = self.work / "new" / "nested" / "hidden.ignored"
        ignored.parent.mkdir(parents=True)
        ignored.write_bytes(b"not in the reviewed tree\n")
        with self.assertRaisesRegex(RuntimeError, "Ignored"):
            r.assert_clean(self.base)
        with self.assertRaisesRegex(RuntimeError, "Ignored"):
            r.commit("hidden", ["new/"])
        ignored.unlink()
        with self.assertRaisesRegex(RuntimeError, "Empty"):
            r.commit("empty", ["file"])
        changed = self.work / "file"
        changed.write_bytes(b"change")
        with self.assertRaisesRegex(RuntimeError, "Dirty"):
            r.assert_clean(self.base)
        with self.assertRaisesRegex(RuntimeError, "scope"):
            r.commit("scope", ["fil"])
        git(self.work, "add", "file")
        with self.assertRaisesRegex(RuntimeError, "staged"):
            r.commit("stage", ["file"])
        git(self.work, "update-index", "--assume-unchanged", "file")
        with self.assertRaisesRegex(RuntimeError, "index flags"):
            r.assert_clean(self.base)
        git(self.work, "config", "remote.origin.pushurl", str(self.root))
        with self.assertRaisesRegex(RuntimeError, "configuration"):
            r.push(self.base)

    def test_banned(self):
        for name in ("a/.GitHub/test", "a/.GitModules", "test/.ENV", ".codex/test",
                     "GIT~1/config", "a/../b", "a/key.pem", "a\\b", "a/stream:1"):
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                _safe_path(self.work, name)
        with self.assertRaises(RuntimeError):
            Repo(self.work, "https://secret@github.com/bad/remote", "main")
        with patch("batchrelay.vcs.subprocess.run", return_value=subprocess.CompletedProcess(
                [], 128, stdout=b"secret", stderr=b"secret")):
            with self.assertRaisesRegex(RuntimeError, r"^Git clone failed \(exit 128\)$"):
                self.repo.clone(self.base)

    def test_drift(self):
        with self.assertRaisesRegex(RuntimeError, "base changed"):
            self.repo.clone("0" * 40)
        with self.assertRaisesRegex(RuntimeError, "reuse"):
            self.repo.clone(self.base)
