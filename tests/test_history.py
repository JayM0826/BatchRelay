"""Real, offline Git history checks for candidate revisions and PAOS records."""

from pathlib import Path
import tempfile
import unittest

from batchrelay.vcs import Repo


class TestHistory(unittest.TestCase):
    notes = ("current", "handover", "progress")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        seed = root / "seed"
        seed.mkdir()
        self.origin = Repo(seed, str(seed), "main")._run
        self.origin("init")
        self.origin("symbolic-ref", "HEAD", "refs/heads/main")
        for name in ("code", *self.notes):
            (seed / name).write_bytes(b"initial\n")
        self.origin("add", "code", *self.notes)
        self.origin("commit", "--no-gpg-sign", "-m", "seed")
        self.base = self.origin("rev-parse", "HEAD")
        self.repo = Repo(root / "src", str(seed), "main")
        self.repo.clone(self.base)
        self.repo.start("relay/local")

    def edit(self, content, *names):
        for name in names:
            (self.repo.path / name).write_bytes(content)
        return self.repo.commit("draft", list(names))

    def test_only_final_tree_and_pinned_parent_reach_local_remote(self):
        r = self.repo
        rejected = self.edit(b"unpublished draft\n", "code")
        blob = r._run("rev-parse", rejected + ":code")
        revised = self.edit(b"corrected\n", "code")
        tree = r._run("rev-parse", revised + "^{tree}")
        aggregate = r.squash(self.base, revised, "Approved work")
        self.assertEqual(r._run("show", "-s", "--format=%P %T %s", "HEAD"),
                         f"{self.base} {tree} Approved work")
        r.push(aggregate)
        self.assertEqual(self.origin("rev-parse", r.branch), aggregate)
        for private in (blob, rejected, revised):
            with self.assertRaises(RuntimeError):
                self.origin("cat-file", "-e", private)
        with self.assertRaisesRegex(RuntimeError, "published"):
            r.squash(self.base, aggregate, "replace")
        r.assert_clean(aggregate)

    def test_empty_stale_dirty_and_unrelated_aggregates_stop(self):
        r = self.repo
        head = self.edit(b"draft\n", "code")
        with self.assertRaisesRegex(RuntimeError, "branch"):
            r.squash(self.base, self.base, "stale")
        (r.path / "local").write_bytes(b"keep\n")
        with self.assertRaisesRegex(RuntimeError, "Dirty"):
            r.squash(self.base, head, "dirty")
        self.assertEqual((r.path / "local").read_bytes(), b"keep\n")
        (r.path / "local").unlink()
        head = self.edit(b"initial\n", "code")
        with self.assertRaisesRegex(RuntimeError, "Empty"):
            r.squash(self.base, head, "no net change")
        other = r._run("commit-tree", r._run("write-tree"), "-m", "unrelated root")
        r._run("update-ref", "refs/heads/main", other, self.base)
        with self.assertRaisesRegex(RuntimeError, "base changed"):
            r.squash(self.base, head, "stale base")
        with self.assertRaisesRegex(RuntimeError, "merge-base"):
            r.squash(other, head, "unrelated")
        r.assert_clean(head)

    def test_rewind_only_exact_clean_checkpoint_then_repair(self):
        r = self.repo
        implementation = self.edit(b"implementation\n", "code")
        head = self.edit(b"checkpoint\n", *self.notes)
        with self.assertRaisesRegex(RuntimeError, "parent"):
            r.rewind_checkpoint(head, self.base, self.notes)
        for scope in ((), self.notes[1:], (*self.notes, "code")):
            with self.assertRaisesRegex(RuntimeError, "paths"):
                r.rewind_checkpoint(head, implementation, scope)
        r.assert_clean(head)
        current = r.path / "current"
        current.write_bytes(b"pending edits\n")
        with self.assertRaisesRegex(RuntimeError, "Dirty"):
            r.rewind_checkpoint(head, implementation, self.notes)
        self.assertEqual(current.read_bytes(), b"pending edits\n")
        self.assertEqual(r._run("rev-parse", "HEAD"), head)
        current.write_bytes(b"checkpoint\n")
        r.rewind_checkpoint(head, implementation, self.notes)
        r.assert_clean(implementation)
        for name in self.notes:
            self.assertEqual((r.path / name).read_bytes(), b"initial\n")
        self.assertEqual((r.path / "code").read_bytes(), b"implementation\n")
        corrected = self.edit(b"revised\n", "code")
        aggregate = r.squash(self.base, corrected, "Final implementation")
        self.assertEqual(r._run("show", "-s", "--format=%P", aggregate), self.base)

    def test_rewind_rejects_extra_files_and_merge_commits(self):
        r = self.repo
        implementation = self.edit(b"implementation\n", "code")
        head = self.edit(b"checkpoint plus unrelated edit\n", *self.notes, "code")
        with self.assertRaisesRegex(RuntimeError, "paths"):
            r.rewind_checkpoint(head, implementation, self.notes)
        r.assert_clean(head)
        merge = r._run("commit-tree", r._run("write-tree"), "-m", "merge",
                       "-p", implementation, "-p", self.base)
        r._run("update-ref", "refs/heads/" + r.branch, merge, head)
        r._head = merge
        with self.assertRaisesRegex(RuntimeError, "parent"):
            r.rewind_checkpoint(merge, implementation, self.notes)
        r.assert_clean(merge)
