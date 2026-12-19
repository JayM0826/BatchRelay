"""Independent checks for the offline cross-batch experiment."""

import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from batchrelay.config import parse
from benchmarks import compare_v06 as ab
from benchmarks.live_v06 import CHECKS
from benchmarks.trial import seed


def sample_row(i, arm, elapsed):
    early = arm == "candidate"
    calls = [(0, 2, "a", True), (1 if early else 4, 3 if early else 6, "b", True),
             (1 if early else 8, 3 if early else 10, "c", True), (8, 9, "d", True)]
    tests = [(1, True)] * (12 if early else 10)
    stats = ab.stats(calls, tests, [3.5, 7, 11], [(2, 3), (6, 7), (10, 11)], 0)
    return dict(sample=i, arm=arm, ok=True, elapsed_s=elapsed, base="a", trees=["x", "y", "z"],
                delivered=True, gates=[1, 2, 3], output_sha256="same", adopted=2 if early else 0,
                adopted_modules=["b", "c"] if early else [], **stats)


class CrossBatchComparison(unittest.TestCase):
    def test_policy_diff_is_only_the_pipeline(self):
        old, new = (ab.plan("a" * 40, 8, enabled) for enabled in (False, True))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "plan.json"
            for policy in (old, new):
                path.write_text(json.dumps(policy), encoding="utf-8")
                self.assertEqual(len(parse(path)["tasks"]), 3)
        self.assertEqual(new.pop("pipeline"), {"lookahead": 2, "early": ["2:b", "3:c"],
                                                "depends_on": {"3:d": ["2:b"]}})
        self.assertEqual(old, new)

    def test_wall_unions_across_owners_and_handover(self):
        # b and c overlap a, each other and the simulated PR wait. Never count pairs twice.
        calls = [(0, 4, "a", True), (1, 5, "b", True), (2, 6, "c", True),
                 (6, 7, None, True), (8, 10, "d", True)]
        stats = ab.stats(calls, [], [3, 7, 11], [(2, 3.5), (6, 7)], 0)
        self.assertEqual((stats["peak_workers"], stats["peak_calls"]), (3, 3))
        self.assertEqual((stats["worker_window_s"], stats["active_s"], stats["agent_s"]), (10, 8, 14))
        self.assertEqual((stats["avg_workers"], stats["avg_active_workers"]), (1.4, 1.75))
        self.assertEqual((stats["overlap_s"], stats["cross_batch_overlap_s"]), (4, 4))
        self.assertEqual((stats["ci_overlap_s"], stats["ahead_s"]), (1.5, 5))
        self.assertEqual(stats["early_modules"], ["b", "c"])
        # Two workers in batch 3 alone do not constitute cross-batch concurrency.
        before = sample_row(1, "baseline", 12)
        self.assertEqual((before["overlap_s"], before["cross_batch_overlap_s"]), (1, 0))

    def test_partial_failure_separates_attempts_and_writes(self):
        stats = ab.stats([(0, 1, "b", False), (1, 2, "b", True)], [(2, False)], [], [], 0)
        self.assertEqual((stats["dispatches"], stats["writes"]), (2, 1))
        self.assertEqual((stats["duplicate_dispatches"], stats["duplicate_writes"]), (1, 0))
        self.assertEqual((stats["failed_calls"], stats["failed_tests"]), (1, 1))
        self.assertEqual(stats["peak_workers"], 1)

    def test_real_python_oracle_enforces_predecessor(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            seed(root, 4)
            tree = root / "seed"
            agent = ab.Agents(0)

            def write(name):
                agent.run(tree, f"Module ID: {name}", True, None, lambda _: None, lambda: None, 30)

            with self.assertRaises(FileNotFoundError):
                write("d")
            for i, name in enumerate("abcd"):
                write(name)
                agent.test(None, tree, ab.TESTS[i], lambda: None, 30)
            self.assertEqual(agent.tests, [(i, True) for i in range(1, 5)])
            (tree / "m2.py").write_bytes(b"def clamp_to(value, bound): return 0\n")
            with self.assertRaises(RuntimeError):
                agent.test(None, tree, ab.TESTS[3], lambda: None, 30)

    def test_matched_pairs_required_even_for_equal_final_trees(self):
        order = ab.sequence("both", 2)
        self.assertEqual(order, [(1, "baseline"), (1, "candidate"), (2, "candidate"), (2, "baseline")])
        runs = [sample_row(i, arm, t) for (i, arm), t in zip(order, (20, 12, 14, 32))]
        self.assertEqual(ab.summary(runs, "both", 2, 8)["speedup"], 2)
        for problem in (dict(trees=["x", "other", "z"]), dict(output_sha256="different"),
                        dict(gates=[1, 2, 2]), dict(duplicate_dispatches=1), dict(duplicate_writes=1),
                        dict(adopted=1), dict(adopted_modules=["b", "d"]), dict(peak_calls=9),
                        dict(failed_tests=1), dict(test_runs=10), dict(cross_batch_overlap_s=0),
                        dict(ok=False), dict(delivered=False)):
            bad = [runs[0], runs[1] | problem, *runs[2:]]
            self.assertNotIn("speedup", ab.summary(bad, "both", 2, 8))
        self.assertFalse(ab.summary(runs[1:], "both", 2, 8)["comparable"])
        single = ab.summary([runs[0]], "baseline", 1, 8)
        self.assertTrue(single["verified"])
        self.assertNotIn("speedup", single)

    def test_live_checks_reject_missing_helper_and_independent_reimplementation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            seed(root, 4, extra_checks=CHECKS)
            tree = root / "seed"

            def test(index, source, expected):
                (tree / f"m{index}.py").write_bytes(source)
                run = subprocess.run([sys.executable, "-S", *ab.TESTS[index-1][1:]], cwd=tree,
                                     capture_output=True, timeout=30)
                self.assertEqual(run.returncode, expected, run.stderr)
                self.assertIn(b"Ran 2 tests", run.stderr)

            test(2, b"def clamp(value): return min(2, max(-2, value))\n", 1)
            test(2, ab.SOURCES["b"], 0)
            test(4, b"def clamp(value): return min(4, max(-4, value))\n", 1)
            test(4, b"import m2\ndef clamp(value): return m2.clamp_to(value, 4)\n", 0)

    def test_pinned_archive_rejected_before_import(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as archive:
            for name in ("batchrelay/__init__.py", "batchrelay/../outside.py"):
                content = b"raise SystemExit(4)\n"
                info = tarfile.TarInfo(name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
        with patch.object(ab, "git", return_value=buf.getvalue()), tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "snapshot"
            with self.assertRaises(ValueError):
                ab.stage(target, True)
            self.assertFalse(target.exists())

    def test_child_failure_keeps_logs_private(self):
        exc = subprocess.CalledProcessError(1, ["private"], stderr=b"private")
        with patch("subprocess.run", side_effect=exc):
            self.assertEqual(ab.sample(Path("private")), dict(ok=False, error="CalledProcessError"))
