"""Reproduce a documentation advance against real, local Git repositories."""
import errno
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from batchrelay import paos
from batchrelay.isolation import _delta
from batchrelay.reconcile import _rewrite, check_anchors, rebuild, validate_policy
from batchrelay.vcs import Repo


class ReconciliationPolicy(unittest.TestCase):
    def test_only_explicit_documentation_and_media(self):
        paths = ["README.md", "README.zh-CN.md", "docs/", "assets/film/", "media/poster.png"]
        self.assertEqual(validate_policy({"allowed": paths}),
                         {"allowed": paths, "max_attempts": 1})
        for policy in ({}, None, {"allowed": []}, {"allowed": paths, "max_attempts": True},
                       {"allowed": paths, "max_attempts": 2}, {"allowed": paths, "extra": 1}):
            with self.subTest(policy=policy), self.assertRaises(RuntimeError):
                validate_policy(policy)
        for name in ("AGENTS.md", ".github/workflows/", ".git/config", ".gitattributes",
                     "PROGRESS.md", "management/HANDOVER.md", "tools/", "tools/batch_brief.py",
                     "docs/../", "docs/AGENTS.override.md", "docs/.env", "docs/.git/config",
                     "docs/scripts/", "docs/management/", "docs/test.py", "docs/ＣＯＤＥＸ.md",
                     "docs/CMakeLists.txt", "docs/constraints.txt", "docs/notes.TXT",
                     "assets/log.js", "assets/app.ps1", "assets/check.html", "media/con.jpg"):
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                validate_policy({"allowed": [name]})

    def test_only_unambiguous_current_anchor_is_rewritten(self):
        branch = "relay/batch-12-aaaaaaaaaa"
        line = f"Batch 12 · `{branch}` · `aaaaaaaa` → `bbbbbbbb` · Test / 测试\r\n"
        old = f"Batch 11 · `{branch}` · `aaaaaaaa` → `bbbbbbbb`\r\n"

        def rewrite(text):
            return _rewrite(text.encode(), 12, branch, "a"*40, "b"*40, "c"*40, "d"*40, False)

        result = rewrite(old + line).decode()
        self.assertEqual(result, old + line.replace("`aaaaaaaa`", "`cccccccc`")
                         .replace("`bbbbbbbb`", "`dddddddd`"))
        for bad in (old, line*2, line.replace("bbbbbbbb", "b0000000"),
                    line.replace(branch, "wrong"), line.replace("→", "?"),
                    "header\u2028" + line, "header\r" + line):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                rewrite(bad)

    def test_initial_bound_records_must_support_replay_without_edits(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        branch, base, impl = "relay/batch-12-aaaaaaaaaa", "a"*40, "b"*40
        for name in paos.CHECKPOINTS:
            data = f"Batch 12 · `{branch}` · `aaaaaaaa` → `bbbbbbbb` · Test / 测试\n"
            if name == paos.CHECKPOINTS[0]:
                data += f"Branch / 分支 · `{branch}`\nBaseline / 基线 · `{impl}`\n"
            path = folder / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(data.encode())
        check_anchors(folder, 12, branch, base, impl)
        note = folder / paos.CHECKPOINTS[0]
        self.assertIn(impl.encode(), note.read_bytes())
        for name in paos.CHECKPOINTS:
            path = folder / name
            original = path.read_bytes()
            path.write_bytes(original.replace(b"`bbbbbbbb`", b"`cccccccc`"))
            with self.assertRaises(RuntimeError):
                check_anchors(folder, 12, branch, base, impl)
            path.write_bytes(original)
        note.write_bytes(note.read_bytes().replace(b"\nBaseline", b"\rBaseline"))
        with self.assertRaises(RuntimeError):
            check_anchors(folder, 12, branch, base, impl)


def _cleanup_checkout(folder):
    """Retry only a late entry in a disposable Git directory after the test."""
    for delay in (0.05, 0.15, 0.4):
        try:
            folder.cleanup()
            return
        except OSError as exc:
            if exc.errno != errno.ENOTEMPTY or Path(exc.filename or "").name != ".git":
                raise
            time.sleep(delay)
    folder.cleanup()  # A persistent failure must still fail the suite.


class FixtureCleanup(unittest.TestCase):
    @patch("time.sleep")
    def test_only_transient_git_directory_races_are_retried(self, sleep):
        folder = Mock()
        late = OSError(errno.ENOTEMPTY, "not empty", ".git")
        folder.cleanup.side_effect = [late, None]
        _cleanup_checkout(folder)
        self.assertEqual(folder.cleanup.call_count, 2)
        sleep.assert_called_once()
        for error, attempts in ((late, 4), (OSError(errno.ENOTEMPTY, "not empty", "src"), 1),
                                (OSError(errno.EACCES, "denied", ".git"), 1)):
            folder.cleanup.reset_mock()
            folder.cleanup.side_effect = error
            with self.assertRaises(OSError):
                _cleanup_checkout(folder)
            self.assertEqual(folder.cleanup.call_count, attempts)


class Rebuild(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(_cleanup_checkout, folder)
        self.root = Path(folder.name).resolve()
        self.seed = self.root / "seed"
        self.seed.mkdir()
        self.git = Repo(self.seed, str(self.seed), "main")._run
        self.git("init")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        for name in ("src/code", "src/remove", "README.md", "docs/old.md", *paos.CHECKPOINTS):
            path = self.seed / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"initial\n")
        self.base = self.save()
        self.old = Repo(self.root / "old", str(self.seed), "main")
        self.old.clone(self.base)
        self.branch = "relay/batch-12-" + self.base[:10]
        self.old.start(self.branch)
        (self.old.path / "src/code").write_bytes(b"updated\n")
        (self.old.path / "src/remove").unlink()
        (self.old.path / "src/new").write_bytes(b"new file\n")
        self.impl = self.old.commit("work", ["src/"])
        self.options = dict(old_base=self.base, head=self.impl, implementation=None,
                            branch=self.branch, allowed=["src/"], is_paos=False,
                            drift_allowed=["README.md", "docs/", "assets/film/"],
                            title="[BatchRelay #12] work")

    def save(self):
        self.git("add", "-A")
        self.git("commit", "--no-gpg-sign", "-m", "main")
        return self.git("rev-parse", "HEAD")

    def advance(self, *, merge=False):
        (self.seed / "README.md").write_bytes(b"new documentation\n")
        (self.seed / "docs/old.md").unlink()
        media = self.seed / "assets/film"
        media.mkdir(parents=True)
        (media / "preview.gif").write_bytes(b"GIF89a\x00\xff")
        self.new = self.save()
        if merge:
            tip = self.new
            self.new = self.git("commit-tree", self.git("write-tree"), "-p", self.base,
                                "-p", tip, "-m", "Merge documentation")
            self.git("update-ref", "refs/heads/main", self.new, tip)
        self.fresh = Repo(self.root / "fresh", str(self.seed), "main")
        self.fresh.clone(self.new)
        self.options["new_base"] = self.new

    def replay(self, **overrides):
        return rebuild(self.old, self.fresh, **(self.options | overrides))

    def test_generic_identical_delta_including_deletion_and_unmodified_upstream(self):
        self.advance(merge=True)
        impl, head, paths = self.replay()
        self.assertEqual(paths, ["README.md", "assets/film/preview.gif", "docs/old.md"])
        self.assertEqual(head, impl)
        self.assertEqual(self.fresh._run("show", "-s", "--format=%P", head), self.new)
        self.assertEqual(_delta(self.old, self.base, self.impl), _delta(self.fresh, self.new, impl))
        self.assertEqual((self.fresh.path / "README.md").read_bytes(), b"new documentation\n")
        self.assertFalse((self.fresh.path / "src/remove").exists())
        self.assertFalse((self.fresh.path / "docs/old.md").exists())
        self.assertEqual(self.fresh.branch, self.branch)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.new)
        self.old.assert_clean(self.impl)
        self.fresh.assert_clean(head)

    def test_paos_rebuilds_only_two_commits_and_preserves_history(self):
        history = f"Prior evidence / 历史证据 · `{self.base[:8]}` → `{self.impl[:8]}`\n"

        def record(base, impl):
            return (f"Batch 12 · `{self.branch}` · `{base[:8]}` → `{impl[:8]}` · Code / 代码\n"
                    + history)

        for name in paos.CHECKPOINTS:
            text = record(self.base, self.impl)
            if name == paos.CHECKPOINTS[0]:
                text = (f"Branch / 分支 · `{self.branch}`\nBaseline / 基线 · `BASELINE_SHA`\n"
                        + text + "## Next batch / 下一批\n- Batch / 批次 · 13\n"
                        "- Agent limit / 子 Agent 上限 · 8\n"
                        + "".join(f"- {label} · Test / 测试\n" for label in paos._TEXT.values()))
            (self.old.path / name).write_bytes(text.encode())
        paos.checkpoint(self.old.path, 12, self.branch, self.impl)
        head = self.old.commit("checkpoint", list(paos.CHECKPOINTS))
        self.advance()
        impl, tip, _ = self.replay(head=head, implementation=self.impl, is_paos=True,
                                   allowed=["src/", *paos.CHECKPOINTS])
        self.assertEqual(self.fresh._run("show", "-s", "--format=%P", tip), impl)
        self.assertEqual(self.fresh._run("show", "-s", "--format=%P", impl), self.new)
        self.assertEqual(_delta(self.old, self.base, self.impl), _delta(self.fresh, self.new, impl))
        self.assertEqual(set(self.fresh.paths(impl, tip)), set(paos.CHECKPOINTS))
        for name in paos.CHECKPOINTS:
            old = (self.old.path / name).read_text("utf-8")
            expected = old.replace(record(self.base, self.impl), record(self.new, impl))
            expected = expected.replace(f"`{self.impl}`", f"`{impl}`")
            self.assertEqual((self.fresh.path / name).read_text("utf-8"), expected)
        self.old.assert_clean(head)

        checkpoint = paos.checkpoint

        def tamper(cwd, *args):
            checkpoint(cwd, *args)
            (cwd / "PROGRESS.md").write_bytes(b"unapproved replacement\n")

        self.fresh = Repo(self.root / "tamper", str(self.seed), "main")
        self.fresh.clone(self.new)
        with patch.object(paos, "checkpoint", side_effect=tamper), \
                self.assertRaisesRegex(RuntimeError, "differs"):
            self.replay(head=head, implementation=self.impl, is_paos=True,
                        allowed=["src/", *paos.CHECKPOINTS])
        self.old.assert_clean(head)

    def test_rejects_scope_aliases_ref_drift_and_extra_parents(self):
        (self.seed / "docs/kelvin.md").write_bytes(b"upstream\n")
        self.advance()
        for scope in ("docs/", "docs/kelvin.md/topic", "DOCS/KELVIN.md"):
            with self.subTest(scope=scope), self.assertRaisesRegex(RuntimeError, "overlap"):
                self.replay(allowed=["src/", scope])
        with self.assertRaisesRegex(RuntimeError, "policy"):
            self.replay(drift_allowed=["README.md"])
        with self.assertRaisesRegex(RuntimeError, "scope"):
            self.replay(allowed=["src/new"])
        (self.old.path / "extra").write_bytes(b"unreviewed\n")
        with self.assertRaisesRegex(RuntimeError, "Dirty"):
            self.replay()
        extra = self.old.commit("unexpected second commit", ["extra"])
        with self.assertRaisesRegex(RuntimeError, "parents"):
            self.replay(head=extra)
        self.fresh._run("update-ref", "refs/remotes/origin/main", self.base, self.new)
        with self.assertRaisesRegex(RuntimeError, "ref"):
            self.replay(head=extra)
        self.fresh.assert_clean(self.new)

    def test_reverted_script_cannot_hide_inside_a_docs_advance(self):
        file = self.seed / "docs/executable.py"
        file.write_bytes(b"unexpected\n")
        self.save()
        file.unlink()
        self.advance()
        with self.assertRaisesRegex(RuntimeError, "documentation"):
            self.replay()
        self.fresh.assert_clean(self.new)

    def test_executable_document_and_unrelated_history_are_refused(self):
        self.git("update-index", "--chmod=+x", "README.md")
        self.git("commit", "--no-gpg-sign", "-m", "change mode")
        tip = self.git("rev-parse", "HEAD")
        self.fresh = Repo(self.root / "unsafe", str(self.seed), "main")
        self.fresh.clone(tip)
        with self.assertRaisesRegex(RuntimeError, "non-executable"):
            self.replay(new_base=tip)
        unrelated = self.git("commit-tree", self.git("write-tree"), "-m", "new root")
        self.git("update-ref", "refs/heads/main", unrelated, tip)
        self.fresh = Repo(self.root / "other", str(self.seed), "main")
        self.fresh.clone(unrelated)
        with self.assertRaisesRegex(RuntimeError, "merge-base"):
            self.replay(new_base=unrelated)
        self.old.assert_clean(self.impl)
