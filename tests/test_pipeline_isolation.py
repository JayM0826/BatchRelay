"""Real Git, local and disposable. Early objects must never enter the coordinator."""
from copy import copy
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from batchrelay.isolation import integrate, module_repo, synchronize
from batchrelay.vcs import Repo


class PipelineIsolation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(TemporaryDirectory())).resolve()
        seed = cls.root / "seed"
        seed.mkdir()
        git = Repo(seed, str(seed), "main")._run
        git("init")
        git("symbolic-ref", "HEAD", "refs/heads/main")
        (seed / "src").mkdir()
        (seed / "src/code").write_bytes(b"old\n")
        (seed / "gone").write_bytes(b"obsolete\n")
        git("add", "-A")
        git("commit", "--no-gpg-sign", "-m", "seed")
        cls.base = git("rev-parse", "HEAD")
        early = Repo(cls.root / "early", str(seed), "main")
        early.clone(cls.base)
        early.start("relay/batch-1")
        cls.source = module_repo(early, cls.root / "snapshot", "snapshot", cls.base)
        cls.draft = module_repo(cls.source, cls.root / "worker", "worker", cls.base)
        (cls.draft.path / "src/code").write_bytes(b"worker\n")
        (cls.draft.path / "gone").unlink()
        (cls.draft.path / "nested").mkdir()
        (cls.draft.path / "nested/out").write_bytes(b"new file\n")
        cls.allowed = ["src/", "gone", "nested/"]
        cls.head = cls.draft.commit("work", cls.allowed)
        cls.official = Repo(cls.root / "official", str(seed), "main")
        cls.official.clone(cls.base)
        cls.official.start("relay/batch-2")
        (cls.official.path / "prior").write_bytes(b"already integrated\n")
        cls.current = cls.official.commit("earlier module", ["prior"])

    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory(dir=self.root)))
        self.parent = self.duplicate(self.official, "parent")
        self.child = self.duplicate(self.draft, "child")
        self.args = dict(parent=self.parent, source=self.source, child=self.child, base=self.base,
                         head=self.head, allowed=self.allowed, directory=self.work / "modules",
                         name="worker", check=lambda: None)

    def duplicate(self, repo, name):
        clone = copy(repo)
        clone.path = self.work / name
        shutil.copytree(repo.path, clone.path)
        return clone

    def snapshot(self, repo):
        return {p.relative_to(repo.path): p.read_bytes()
                for p in repo.path.rglob("*") if p.is_file()}

    def reject(self, pattern, **changes):
        args = self.args | changes
        before = self.snapshot(args["parent"])
        with self.assertRaisesRegex(RuntimeError, pattern):
            synchronize(**args)
        self.assertEqual(self.snapshot(args["parent"]), before)
        # Failed staging checkouts stay isolated for diagnosis.
        self.args["directory"] = self.args["directory"].with_name(
            self.args["directory"].name + "-next")

    def test_retestable_clone_on_current_tip_then_normal_integration(self):
        original = [self.snapshot(repo) for repo in (self.parent, self.child, self.source)]
        fresh, tip = synchronize(**self.args)
        self.assertEqual(original, [self.snapshot(r) for r in (self.parent, self.child, self.source)])
        self.assertEqual(fresh.path, self.work / "modules/worker")
        self.assertEqual(fresh._run("remote"), "")
        self.assertEqual(fresh._run("rev-parse", "HEAD^"), self.current)
        self.assertEqual(fresh._run("rev-parse", "refs/heads/" + fresh.base), self.current)
        fresh.assert_clean(tip)
        self.assertEqual((fresh.path / "prior").read_bytes(), b"already integrated\n")
        self.assertEqual((fresh.path / "src/code").read_bytes(), b"worker\n")
        self.assertEqual((fresh.path / "nested/out").read_bytes(), b"new file\n")
        self.assertFalse((fresh.path / "gone").exists())
        merged = integrate(self.parent, fresh, self.current, tip, self.allowed)
        self.assertEqual(self.parent._run("rev-parse", merged + "^{tree}"),
                         fresh._run("rev-parse", tip + "^{tree}"))

    def test_identity_paths_and_cancellation(self):
        def stop():
            raise RuntimeError("stopped")

        self.reject("module", name="peer")
        self.reject("module", name="../worker")
        self.reject("separate", directory=self.parent.path)
        self.reject("separate", directory=self.child.path)
        self.reject("directory", directory=self.parent.path / "junk/../../escaping")
        self.reject("Protected", allowed=[".git/config"])
        self.reject("scope", allowed=["src/"])
        self.reject("checkout", head=self.base)
        self.reject("origin", source=self.duplicate(self.source, "different"))
        self.reject("reuse", directory=self.root)
        self.reject("stopped", check=stop)

    def test_dirty_inputs_baseline_and_metadata(self):
        for repo in (self.parent, self.source, self.child):
            with self.subTest(repo=repo.path.name):
                extra = repo.path / "junk"
                extra.write_bytes(b"dirty")
                try:
                    self.reject("Dirty")
                finally:
                    extra.unlink()
        info = self.child.path / ".git/info/grafts"
        info.write_bytes(b"")
        self.reject("metadata")
        info.unlink()
        self.child._run("update-ref", "refs/heads/" + self.child.base, self.head)
        self.reject("baseline")
        self.child._run("config", "test.changed", "yes")
        self.reject("configuration")

    def test_overlapping_file_case_and_ancestor(self):
        for number, name in enumerate(("src/code", "Nested/OUT", "nested")):
            with self.subTest(name=name):
                repo = self.duplicate(self.official, "conflict" + str(number))
                path = repo.path / name
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(b"official update\n")
                repo.commit("conflict", [name])
                self.reject("Overlapping", parent=repo)

    def test_unrelated_base_or_extra_commit(self):
        repo = self.duplicate(self.official, "unrelated")
        repo._head = repo._run("commit-tree", "HEAD^{tree}", "-m", "another root")
        repo._run("update-ref", "refs/heads/" + repo.branch, repo._head)
        self.reject("merge-base|ancestor", parent=repo)
        (self.child.path / "src/code").write_bytes(b"extra\n")
        extra = self.child.commit("extra", self.allowed)
        self.reject("one pinned", head=extra)

    def test_reject_link_and_tree_drift(self):
        child = module_repo(self.source, self.work / "link", "worker", self.base)
        blob = child._run("rev-parse", "HEAD:src/code")
        child._run("update-index", "--add", "--cacheinfo", "120000," + blob + ",src/link")
        child._run("checkout-index", "--", "src/link")
        child._run("commit", "--no-gpg-sign", "-m", "forged symlink")
        child._head = child._run("rev-parse", "HEAD")
        self.reject("link|reparse", child=child, head=child._head)

        run = Repo._run

        def drift(repo, *args):
            if args == ("write-tree",):
                return run(repo, "rev-parse", "HEAD^{tree}")
            return run(repo, *args)

        with patch.object(Repo, "_run", drift):
            self.reject("tree differs")
