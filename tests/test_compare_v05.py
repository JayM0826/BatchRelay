"""Same fixture, real local DAG and delivery checks without a release clone in CI."""
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from batchrelay.config import parse
from batchrelay.graph import schedule, waves
from benchmarks import compare_v05 as ab
from benchmarks.trial import seed


class PairedV05(unittest.TestCase):
    def test_only_dynamic_switch_changes_between_plans(self):
        before, after = (ab.plan("a" * 40, 8, enabled) for enabled in (False, True))
        original = after["pool"].pop("dynamic")
        self.assertEqual(original, 1)
        self.assertEqual(after, before)
        after["pool"]["dynamic"] = original
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "plan.json"
            for plan in (before, after):
                path.write_text(json.dumps(plan), encoding="utf8")
                parsed = parse(path)
                self.assertEqual(parsed["tests"], ab.TESTS)
                self.assertEqual([len(w) for w in waves(schedule(parsed["tasks"][0]["modules"]))],
                                 [4, 4])

    def test_real_fixture_rejects_only_first_second_group_then_rechecks_all(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            seed(root, 8)
            cwd = root / "seed"
            fixture = ab.Workers(True, 0)
            def worker(index):
                return fixture.run(cwd, f"Module ID: m{index}\n{ab.CONTRACT}", True,
                                   None, lambda _: None, lambda: None, 60)
            with self.assertRaises(FileNotFoundError):
                worker(5)
            for i in range(1, 9):
                worker(i)
            fixture.test(None, cwd, ab.TESTS[0], lambda: None, 60)
            with self.assertRaises(ab.Interrupted):
                fixture.test(None, cwd, ab.TESTS[1], lambda: None, 60)
            for cmd in ab.TESTS:
                fixture.test(None, cwd, cmd, lambda: None, 60)
            self.assertEqual(fixture.passed, [1, 1, 2])
            (cwd / "m6.py").write_text("def clamp(v): return 0\n")
            with self.assertRaises(subprocess.CalledProcessError):
                fixture.test(None, cwd, ab.TESTS[1], lambda: None, 60)

    def test_rejects_bad_archive_before_import_and_ignores_unsafe_members(self):
        buf = io.BytesIO()
        source = b"raise SystemExit(91)\n"
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for path in ("batchrelay/__init__.py", "batchrelay/../outside.py", "sitecustomize.py"):
                member = tarfile.TarInfo(path)
                member.size = len(source)
                tf.addfile(member, io.BytesIO(source))
        with tempfile.TemporaryDirectory() as folder, patch.object(ab, "git", return_value=buf.getvalue()):
            target = Path(folder) / "snapshot"
            with self.assertRaises(ValueError):
                ab.stage(target, True)
            self.assertFalse(target.exists())
            with patch.object(ab, "PIN", ab.digest({"__init__.py": source})):
                ab.stage(target, True)
            self.assertFalse((target / "outside.py").exists())
            self.assertEqual((target / "batchrelay/__init__.py").read_bytes(), source)

    def test_comparison_requires_matched_tree_tests_and_valid_recovery(self):
        rows = [dict(sample=i, arm=arm, ok=True, delivered=True, final_tests=8, passed_groups=[1, 1, 2],
                     recovery="restart" if arm == "baseline" else "resume", base="A", tree="B",
                     output_sha256="C", elapsed_s=t, peak_workers=3, avg_workers=2, recovery_s=t / 2,
                     overlap_s=1, overlap_ratio=.5, turns=10, writes=8, successors_before_last_root=0)
                for (i, arm), t in zip(ab.order(2), (8, 6, 4, 12))]
        report = ab.summary(rows, 2, True)
        self.assertEqual(report["speedup"], 2)
        self.assertEqual(report["baseline"]["median_recovery_s"], 5)
        for change in (dict(tree="different"), dict(recovery="restart"), dict(passed_groups=[1, 2]),
                       dict(final_tests=7), dict(output_sha256="other"), dict(ok=False), dict(sample=3)):
            altered = [rows[0], rows[1] | change, *rows[2:]]
            self.assertNotIn("speedup", ab.summary(altered, 2, True))
        self.assertFalse(ab.summary(rows[:-1], 2, True)["comparable"])

    def test_sanitized_child_failure(self):
        error = subprocess.CalledProcessError(1, ["private"], stderr=b"internal diagnostic")
        with patch("subprocess.run", side_effect=error):
            self.assertEqual(ab.sample(Path("private")), dict(ok=False, error="CalledProcessError"))
