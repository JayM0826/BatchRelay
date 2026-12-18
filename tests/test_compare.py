"""In CI only one release is installed. Exercise both plan shapes and the shared oracle."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from batchrelay.config import configured_commands, parse
from batchrelay.graph import schedule, waves
from benchmarks import compare, compare_live, trial


def row(arm, i, seconds, fault=False):
    return dict(ok=True, arm=arm, sample=i, elapsed_s=seconds, output_sha256="tree", base="seed",
                delivered=not fault, detection_s=seconds / 2 if fault else None,
                prompt_bytes=100, peak_workers=2, overlap_ratio=.25, overlap_s=1., peak_tests=1)


class PairedBenchmark(unittest.TestCase):
    def test_live_runner_simulates_a_terminal_revision_without_publishing(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from batchrelay.state import Journal

        class Scripted(compare.Fixture):
            def probe(self):
                return "0.0.1"

        agent = Scripted(False, 0)
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(StringIO()), \
                patch("batchrelay.codex.Codex", return_value=agent), \
                patch("batchrelay.checks.run_test", agent.test):
            root = Path(directory)
            result = compare_live.measure(root, False, 4, "offline")
            self.assertTrue(result["ok"], result)
            data = Journal(root, 1).data
            self.assertEqual(data["merged"], data["head"])
            self.assertEqual(result["coverage"], "full")
            self.assertEqual(sorted(agent.passed), [1, 2, 3, 4])

    def test_live_uses_same_oracle_but_preserves_host_protections(self):
        for candidate in (True, False):
            plan = compare_live.settings("a" * 40, candidate, 8)
            self.assertEqual(plan["tests"], compare.TESTS)
            self.assertEqual(len(plan["tasks"][0]["modules"]), 8)
            self.assertGreater(plan["pool"]["cpu_limit_percent"], 0)
            self.assertGreater(plan["pool"]["memory_per_weight_mib"], 0)
            self.assertEqual(plan["pool"]["max_revisions"], 0)
            self.assertEqual(plan["pool"]["max_turns"], 10)

    def test_live_requires_explicit_flag_before_any_probe(self):
        from contextlib import redirect_stderr
        from io import StringIO
        with patch("sys.argv", ["compare_live", "--baseline", ".", "--output", "ignored"]), \
                patch.object(compare_live, "sample") as sample, redirect_stderr(StringIO()), \
                self.assertRaises(SystemExit):
            compare_live.main()
        sample.assert_not_called()

    def test_identical_work_with_different_schedules(self):
        specs = []
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "plan.json"
            for candidate in (False, True):
                path.write_text(json.dumps(compare.plan("a" * 40, 8, candidate)), encoding="utf-8")
                spec = parse(path)
                task = spec["tasks"][0]
                specs.append(task)
                self.assertEqual(configured_commands(spec, task), compare.TESTS)
                self.assertEqual(spec["pool"]["max_agents"], 8)
                widths = [len(wave) for wave in waves(schedule(task["modules"]))]
                self.assertEqual(widths, [8] if candidate else [4, 4])
        baseline, candidate = specs
        self.assertEqual(baseline["allowed"], candidate["allowed"])
        for before, after in zip(baseline["modules"], candidate["modules"]):
            for key in ("id", "goal", "allowed"):
                self.assertEqual(before[key], after[key])
            contract, = after["consumes"]
            self.assertIn(candidate["contracts"][contract], baseline["context"])

    def test_real_python_oracle_and_single_fault(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            trial.seed(root, 4)
            tree = root / "seed"
            fixture = compare.Fixture(False, 0)
            for name in fixture.files:
                fixture.run(tree, f"Module ID: {name}\n", True, None, lambda _: None, lambda: None, 30)
            for command in compare.TESTS:
                fixture.test(None, tree, command, lambda: None, 30)
            self.assertEqual(fixture.passed, [1, 2, 3, 4])
            broken = compare.Fixture(True, 0)
            self.assertEqual([m for m in fixture.files if fixture.files[m] != broken.files[m]], ["m4"])
            (tree / "m4.py").write_bytes(broken.files["m4"][1])
            with self.assertRaises(compare.BoundaryFailure):
                broken.test(None, tree, compare.TESTS[3], lambda: None, 30)
            self.assertIsNotNone(broken.detected)
            other = compare.Fixture(True, 0)
            (tree / "m4.py").write_text("raise RuntimeError()", encoding="utf-8")
            with self.assertRaises((RuntimeError, subprocess.CalledProcessError)):
                other.test(None, tree, compare.TESTS[3], lambda: None, 30)
            self.assertIsNone(other.detected)
            with self.assertRaises(ValueError):
                other.test(None, tree, ["python", "-V"], lambda: None, 30)

    def test_stage_verifies_source_before_import_and_ignores_cached_bytecode(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "batchrelay"
            src.mkdir()
            (src / "__init__.py").write_bytes(b"raise SystemExit(98)\r\n")
            (src / "engine.pyc").write_bytes(b"unexpected")
            target = root / "snapshot"
            with self.assertRaises(ValueError):
                compare.stage(root, target, baseline=True)
            self.assertFalse(target.exists())
            pin = compare.digest({"__init__.py": b"raise SystemExit(98)\n"})
            with patch.object(compare, "PIN", pin):
                self.assertEqual(compare.stage(root, target, baseline=True), pin)
            self.assertEqual([p.name for p in (target / "batchrelay").iterdir()], ["__init__.py"])

    def test_alternating_order_and_primary_metric(self):
        self.assertEqual(list(compare.order(2)), [(1, "baseline"), (1, "candidate"),
                                                 (2, "candidate"), (2, "baseline")])
        runs = [row(arm, i, sec) for (i, arm), sec in zip(compare.order(2), [3, 1, 3, 5])]
        stats = compare.summary(runs)
        self.assertEqual(stats["speedup"], 2)
        self.assertEqual(stats["primary"], "elapsed_s")
        self.assertEqual(stats["deliveries"], 4)
        fault = [row("baseline", 1, 8, True), row("candidate", 1, 4, True)]
        fault[1]["detection_s"] = 1
        stats = compare.summary(fault)
        self.assertEqual(stats["primary"], "detection_s")
        self.assertEqual(stats["speedup"], 4)
        self.assertEqual(stats["deliveries"], 0)
        self.assertEqual(stats["expected_rejections"], 2)

    def test_unpaired_failed_or_unequal_outputs_never_report_speedups(self):
        first, second = row("baseline", 1, 2), row("candidate", 1, 1)
        for case in [[], [first], [first, first], [first, second | {"base": "another"}],
                     [first, second | {"output_sha256": "other"}],
                     [first, dict(arm="candidate", sample=1, ok=False)]]:
            result = compare.summary(case)
            self.assertFalse(result["comparable"])
            self.assertNotIn("speedup", result)

    def test_child_failure_does_not_export_traceback_or_path(self):
        error = subprocess.CalledProcessError(1, ["private"], stderr=b"sensitive details")
        with patch("subprocess.run", side_effect=error):
            result = compare.sample(Path("private"))
        self.assertEqual(result, {"ok": False, "error": "CalledProcessError"})
