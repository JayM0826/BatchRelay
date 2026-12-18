"""Exercise real local feature clones, without Codex, a server or credentials."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import threading
import unittest

from batchrelay.isolation import integrate, module_repo
from batchrelay.vcs import Repo


class TestIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name).resolve()
        cls.seed = cls.root / "seed"
        cls.seed.mkdir()
        git = Repo(cls.seed, str(cls.seed), "main")._run
        git("init")
        git("symbolic-ref", "HEAD", "refs/heads/main")
        (cls.seed / "file").write_bytes(b"original\n")
        (cls.seed / "old").write_bytes(b"obsolete\n")
        git("add", "file", "old")
        git("commit", "--no-gpg-sign", "-m", "seed")
        cls.base = git("rev-parse", "HEAD")

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.repo = Repo(self.work / "parent", str(self.seed), "main")
        self.repo.clone(self.base)
        self.repo.start("relay/batch-1")

    def test_concurrent_clones_and_unpublished_wave(self):
        repo = self.repo
        barrier = threading.Barrier(2, timeout=30)

        def develop(name):
            child = module_repo(repo, self.work / name, name, self.base)
            barrier.wait()
            self.assertEqual(child._run("remote"), "")
            self.assertEqual(child.branch, "module/" + name)
            for obj in (repo.path / ".git/objects").rglob("*"):
                if obj.is_file():
                    self.assertFalse(os.path.samefile(obj, child.path / obj.relative_to(repo.path)))
            if name == "code":
                (child.path / "file").write_bytes(b"updated\n")
                (child.path / "old").unlink()
                allowed = ["file", "old"]
            else:
                (child.path / "docs").mkdir()
                (child.path / "docs/例 [abc]").write_bytes(b"draft\n")
                allowed = ["docs/"]
            return child, child.commit(name, allowed), allowed

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(develop, ["code", "docs"])
        repo.assert_clean(self.base)
        self.assertFalse((first[0].path / "docs").exists())
        self.assertEqual((second[0].path / "file").read_bytes(), b"original\n")
        current = self.base
        for child, head, allowed in (first, second):
            before = current
            current = integrate(repo, child, self.base, head, allowed)
            self.assertEqual(repo._run("show", "-s", "--format=%P", current), before)
            self.assertEqual(repo.paths(before, current), child.paths(self.base, head))
        next_wave = module_repo(repo, self.work / "next", "next", current)
        self.assertEqual((next_wave.path / "file").read_bytes(), b"updated\n")
        self.assertFalse((next_wave.path / "old").exists())
        self.assertEqual((next_wave.path / "docs/例 [abc]").read_bytes(), b"draft\n")
        self.assertEqual((self.seed / "file").read_bytes(), b"original\n")

    def test_scope_dirt_and_ref_drift(self):
        repo = self.repo
        with self.assertRaisesRegex(RuntimeError, "separate"):
            module_repo(repo, repo.path / "nested", "nested", self.base)
        child = module_repo(repo, self.work / "child", "code", self.base)
        (child.path / "file").write_bytes(b"new\n")
        head = child.commit("work", ["file"])
        with self.assertRaisesRegex(RuntimeError, "scope"):
            integrate(repo, child, self.base, head, ["fil"])
        for path in (repo.path, child.path):
            (path / "dirty").write_bytes(b"unexpected\n")
            with self.assertRaisesRegex(RuntimeError, "Dirty"):
                integrate(repo, child, self.base, head, ["file"])
            (path / "dirty").unlink()
        child._run("update-ref", "refs/heads/" + child.base, head)
        with self.assertRaisesRegex(RuntimeError, "baseline"):
            integrate(repo, child, self.base, head, ["file"])
        child._run("update-ref", "refs/heads/" + child.branch, self.base)
        with self.assertRaisesRegex(RuntimeError, "branch"):
            integrate(repo, child, self.base, head, ["file"])
        repo.assert_clean(self.base)

    def test_overlapping_sibling_and_extra_commits(self):
        repo = self.repo
        child = module_repo(repo, self.work / "code", "code", self.base)
        (child.path / "file").write_bytes(b"worker edit\n")
        head = child.commit("worker", ["file"])
        (repo.path / "file").write_bytes(b"sibling edit\n")
        sibling = repo.commit("sibling", ["file"])
        with self.assertRaisesRegex(RuntimeError, "Overlapping"):
            integrate(repo, child, self.base, head, ["file"])
        (child.path / "another").write_bytes(b"extra\n")
        head = child.commit("extra", ["another"])
        with self.assertRaisesRegex(RuntimeError, "one pinned"):
            integrate(repo, child, self.base, head, ["file", "another"])
        repo.assert_clean(sibling)

    def test_forged_gitlink_is_rejected_before_application(self):
        child = module_repo(self.repo, self.work / "bad", "bad", self.base)
        child._run("update-index", "--add", "--cacheinfo", "160000", self.base, "sub")
        child._run("commit", "--no-gpg-sign", "-m", "unexpected submodule")
        (child.path / "sub").mkdir()
        child._head = child._run("rev-parse", "HEAD")
        with self.assertRaisesRegex(RuntimeError, "gitlink"):
            integrate(self.repo, child, self.base, child._head, ["sub"])
        self.repo.assert_clean(self.base)
