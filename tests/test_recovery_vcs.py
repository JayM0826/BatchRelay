"""Real Git recovery from isolated local clones, without GitHub or a live model."""

from pathlib import Path
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from batchrelay.paos import CHECKPOINTS
from batchrelay.vcs import Repo


class RecoveryGit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.remote = cls.root / "remote"
        cls.remote.mkdir()
        cls.seed = Repo(cls.remote, str(cls.remote), "main")
        git = cls.seed._run
        git("init")
        git("symbolic-ref", "HEAD", "refs/heads/main")
        for name in ("src/code", "src/old", *CHECKPOINTS):
            path = cls.remote / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"baseline\n")
        git("add", "-A")
        git("commit", "--no-gpg-sign", "-m", "baseline")
        cls.base = git("rev-parse", "HEAD")
        cls.branch = "relay/batch-16-" + cls.base[:10]
        cls.allowed = ["src/", *CHECKPOINTS]
        saved = Repo(cls.root / "checkpoint", str(cls.remote), "main")
        saved.clone(cls.base)
        saved.start(cls.branch)
        (saved.path / "src/old").unlink()
        (saved.path / "src/code").write_bytes(b"updated\n")
        (saved.path / "src/new").write_bytes(b"new\n")
        cls.impl = saved.commit("implementation", ["src/"])
        shutil.copytree(saved.path, cls.root / "generic")
        for name in CHECKPOINTS:
            (saved.path / name).write_bytes(b"checkpoint\n")
        cls.head = saved.commit("handover", list(CHECKPOINTS))

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.root)))
        self.reference = Repo(self.work / "reference", str(self.remote), "main")
        self.reference.clone(self.base)
        self.old = Repo(self.work / "old", str(self.remote), "main")

    def candidate(self, *, paos=False):
        shutil.copytree(self.root / ("checkpoint" if paos else "generic"), self.old.path)
        return dict(reference=self.reference, branch=self.branch, base=self.base,
                    head=self.head if paos else self.impl, allowed=self.allowed,
                    implementation=self.impl if paos else None,
                    checkpoints=CHECKPOINTS if paos else ())

    def reject(self, spec, message, *, restore=False):
        method = self.old.restore_candidate if restore else self.old.reopen_candidate
        with self.assertRaisesRegex(RuntimeError, message):
            method(**spec)
        self.assertIsNone(self.old._config)
        self.assertIsNone(self.old._head)
        self.reference.assert_clean(self.base)

    def test_generic_reopen_and_exact_remote_tip(self):
        spec = self.candidate()
        self.assertIsNone(self.reference.remote_tip(self.branch))
        self.old.reopen_candidate(**spec)
        self.old.assert_clean(self.impl)
        self.assertEqual(self.old.branch, self.branch)
        self.old.push(self.impl)
        self.addCleanup(self.seed._run, "update-ref", "-d", "refs/heads/" + self.branch)
        self.assertEqual(self.reference.remote_tip(self.branch), self.impl)
        # An old clone's tracking refs may predate the push.
        path = self.work / "unaware"
        shutil.copytree(self.root / "generic", path)
        self.old = Repo(path, str(self.remote), "main")
        self.reject(spec, "published", restore=True)
        self.reject(spec, "published")

    def test_ambiguous_ref_or_failed_read_never_means_absence(self):
        ref = "refs/heads/" + self.branch
        for result in (self.impl + "\trefs/heads/nested/" + ref, "0"*40 + "\t" + ref,
                       self.impl[:12] + "\t" + ref, (self.impl + "\t" + ref + "\n") * 2,
                       RuntimeError("transport failed")):
            with self.subTest(result=result), patch.object(self.reference, "_run",
                    side_effect=["", result]), self.assertRaises(RuntimeError):
                self.reference.remote_tip(self.branch)
        with self.assertRaises(RuntimeError):
            self.reference.remote_tip("main/../other")

    def test_deleted_branch_requires_exact_merge(self):
        git = self.seed._run
        ref = "refs/heads/" + self.branch
        git("fetch", "--no-tags", "--", (self.root / "generic").as_posix(), ref)
        tree = git("rev-parse", self.impl + "^{tree}")
        merged = git("commit-tree", tree, "-p", self.base, "-p", self.impl, "-m", "merge")
        git("update-ref", "refs/heads/main", merged, self.base)
        self.addCleanup(git, "update-ref", "refs/heads/main", self.base, merged)

        def recover(name, pins=None):
            repo = Repo(self.work / name, str(self.remote), "main")
            repo.recover(self.branch, self.impl, merged=pins)
            return repo

        pins = (self.base, merged)
        with self.assertRaises(RuntimeError):
            recover("no-proof")
        with self.assertRaisesRegex(RuntimeError, "Cloned main"):
            recover("wrong-main", (self.base, self.impl))
        with self.assertRaisesRegex(RuntimeError, "parents or tree"):
            recover("wrong-parent", (self.impl, merged))
        restored = recover("verified", pins)
        self.assertEqual(restored.branch, self.branch)
        restored.verify_merged(merged, self.base, self.impl)
        restored.assert_clean(merged)
        git("update-ref", ref, self.base)
        self.addCleanup(git, "update-ref", "-d", ref)
        with self.assertRaisesRegex(RuntimeError, "feature branch changed"):
            recover("changed", pins)

    def test_paos_reopens_only_exact_checkpoint_layout(self):
        spec = self.candidate(paos=True)
        self.reject(spec | dict(implementation=None, checkpoints=()), "parents")
        self.reject(spec | dict(checkpoints=CHECKPOINTS[:2]), "checkpoint paths")
        self.reject(spec | dict(allowed=["src/"]), "commit layout")
        self.old.reopen_candidate(**spec)
        self.old.assert_clean(self.head)
        self.old.rewind_checkpoint(self.head, self.impl, CHECKPOINTS)
        self.old.assert_clean(self.impl)
        self.assertEqual((self.old.path / CHECKPOINTS[0]).read_bytes(), b"baseline\n")

    def test_rebuild_interrupted_repair_keeps_original_draft(self):
        spec = self.candidate(paos=True)
        # Reproduce a crash after rewinding the old checkpoint and editing the repair.
        self.old._run("checkout", self.impl, "--", *CHECKPOINTS)
        self.old._run("update-ref", "refs/heads/" + self.branch, self.impl, self.head)
        draft = self.old.path / "src/code"
        draft.write_bytes(b"uncommitted\n")
        original = (self.old.path / ".git/index").read_bytes()
        recovered = self.old.restore_candidate(**spec)
        self.assertIs(recovered, self.reference)
        recovered.assert_clean(self.head)
        self.assertEqual((recovered.path / "src/code").read_bytes(), b"updated\n")
        self.assertEqual(draft.read_bytes(), b"uncommitted\n")
        self.assertEqual((self.old.path / ".git/index").read_bytes(), original)
        self.assertEqual(self.old._run("rev-parse", "HEAD"), self.impl)
        recovered.rewind_checkpoint(self.head, self.impl, CHECKPOINTS)
        recovered.assert_clean(self.impl)

    def test_scope_base_branch_and_metadata_must_match(self):
        spec = self.candidate()
        self.reject(spec | dict(allowed=["src/code"]), "scope")
        self.reject(spec | dict(allowed=["src/new"]), "scope", restore=True)
        self.reject(spec | dict(branch="relay/other"), "branch")
        self.reject(spec | dict(base="1" * 40), "Pinned main")
        grafts = self.old.path / ".git/info/grafts"
        grafts.write_bytes(b"")
        self.reject(spec, "metadata", restore=True)
        grafts.unlink()
        self.old._run("config", "test.changed", "yes")
        self.reject(spec, "configuration")
        self.reject(spec, "configuration", restore=True)

    def test_dirty_staged_ignored_and_linked_files_are_rejected(self):
        spec = self.candidate()
        generated = self.old.path / "generated"
        generated.write_bytes(b"extra\n")
        self.reject(spec, "Dirty")
        (self.old.path / ".git/info/exclude").write_bytes(b"generated\n")
        self.reject(spec, "Ignored")
        generated.unlink()
        tracked = self.old.path / "src/code"
        os.link(tracked, self.work / "sibling")
        self.reject(spec, "link")
        (self.work / "sibling").unlink()
        tracked.write_bytes(b"dirty\n")
        self.reject(spec, "Dirty")
        self.old._run("add", "--", "src/code")
        self.reject(spec, "staged")
        self.old._run("update-index", "--assume-unchanged", "src/code")
        self.reject(spec, "index flags")

    def test_restore_rejects_link_modes_even_without_host_symlinks(self):
        spec = self.candidate()
        git = self.old._run
        blob = git("rev-parse", self.impl + ":src/code")
        git("update-index", "--add", "--cacheinfo", "120000," + blob + ",src/link")
        tree = git("write-tree")
        candidate = git("commit-tree", tree, "-p", self.base, "-m", "invalid mode")
        git("update-ref", "refs/heads/" + self.branch, candidate, self.impl)
        self.reject(spec | dict(head=candidate), "Unsafe|failed", restore=True)
