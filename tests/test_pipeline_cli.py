"""Offline cross-batch projections must match the authorized planning horizon."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from batchrelay import __main__ as app


def task(*modules):
    return dict(goal="private-task", context="private-docs", modules=list(modules),
                allowed=[path for module in modules for path in module["allowed"]])


def module(name, **options):
    return dict(id=name, goal="private-module", allowed=[f"private/{name}"], **options)


class PipelinePreview(unittest.TestCase):
    def setUp(self):
        self.file = Path(self.enterContext(tempfile.TemporaryDirectory())) / "private-plan.json"
        self.plan = dict(repo="example/private", branch="main", revision="a" * 40, first=9,
                         context="private-prompt", tests=[["python", "private-test"]],
                         workflows=["private.yml"], pool={"max_agents": 3},
                         tasks=[task(module("a")),
                                task(module("b", interfaces=["private-api"], weight=2)),
                                task(module("c"), module("later"), module("locked", interfaces=["PRIVATE-api"]),
                                     module("child", depends_on=["c"]))],
                         pipeline={"lookahead": 2, "early": ["10:b", "11:c", "11:later", "11:locked"],
                                   "depends_on": {"11:later": ["9:a"], "11:child": ["10:b"]}})

    def preview(self, *options):
        self.file.write_text(json.dumps(self.plan), encoding="utf-8")
        out, err = StringIO(), StringIO()
        with (patch.object(app, "GitHub") as github, patch.object(app, "Codex") as codex,
              patch.object(app, "home") as home, patch.object(subprocess, "run") as process,
              patch.object(app, "resolve_codex") as resolve, redirect_stdout(out), redirect_stderr(err)):
            app.cli(["plan", str(self.file), *options])
        for mock in (github, codex, home, process, resolve):
            mock.assert_not_called()
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("private", out.getvalue().lower())
        self.assertNotIn(self.plan["revision"], out.getvalue())
        data = json.loads(out.getvalue())
        self.assertFalse(data["launched"])
        return data

    def test_combined_edges_and_per_batch_eligible_roots_in_both_modes(self):
        for options in ([], ["--explain"]):
            with self.subTest(options=options):
                result = self.preview(*options)
                self.assertEqual(result["pipeline"], {
                    "lookahead": 2, "through": 11, "early": self.plan["pipeline"]["early"],
                    "dependencies": {"9:a": [], "10:b": [], "11:c": [], "11:later": ["9:a"],
                                     "11:locked": ["10:b"], "11:child": ["11:c", "10:b"]},
                })
                self.assertEqual([row["early_pool"] for row in result["batches"]],
                                 [["10:b", "11:c"], ["11:c", "11:later"], []])
                for row in result["batches"]:
                    self.assertEqual("insights" in row, bool(options))

    def test_through_clips_graph_grants_pools_and_local_insights(self):
        for options in ([], ["--explain"]):
            for through in (9, 10):
                with self.subTest(options=options, through=through):
                    result = self.preview(*options, "--through", str(through))
                    graph = result["pipeline"]
                    self.assertEqual(graph["through"], through)
                    self.assertEqual(list(graph["dependencies"]), ["9:a", "10:b"][:through - 8])
                    self.assertEqual(graph["early"], [] if through == 9 else ["10:b"])
                    self.assertEqual([row["batch"] for row in result["batches"]], list(range(9, through + 1)))
                    self.assertEqual([row["early_pool"] for row in result["batches"]],
                                     [[]] if through == 9 else [["10:b"], []])
                    self.assertNotIn("locked", json.dumps(result))

    def test_background_capacity_and_lookahead_bound_pools_without_removing_grants(self):
        for cap, expected in [(1, []), (2, ["11:c"]), (3, ["10:b", "11:c"])]:
            self.plan["pool"]["max_agents"] = cap
            result = self.preview()
            self.assertEqual(result["pipeline"]["early"], self.plan["pipeline"]["early"])
            self.assertEqual(result["batches"][0]["early_pool"], expected)
        self.plan["pipeline"]["lookahead"] = 1
        self.assertEqual(self.preview()["batches"][0]["early_pool"], ["10:b"])

    def test_preview_reuses_graph_only_within_one_authorization_window(self):
        from batchrelay import pipeline_graph

        self.file.write_text(json.dumps(self.plan), encoding="utf-8")
        plan = app.parse(self.file)
        with patch.object(pipeline_graph, "dependencies", wraps=pipeline_graph.dependencies) as graph:
            full = app._preview(plan)
            graph.assert_called_once_with(plan)
            short = app._preview(plan, through=9)
            self.assertEqual(short["batches"][0]["early_pool"], [])
            self.assertEqual(full, app._preview(plan))

    def test_invalid_bounds_fail_before_any_output(self):
        self.file.write_text(json.dumps(self.plan), encoding="utf-8")
        for bound in (0, 8, 12):
            with self.subTest(bound=bound):
                result = subprocess.run(
                    [sys.executable, "-B", "-m", "batchrelay", "plan", str(self.file),
                     "--explain", "--through", str(bound)],
                    cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("range", result.stderr)
                self.assertNotIn("private", result.stderr)

    def test_without_pipeline_preserves_legacy_output_even_with_through(self):
        del self.plan["pipeline"]
        for options in ([], ["--explain"]):
            result = self.preview(*options)
            self.assertEqual(result, self.preview(*options, "--through", "9"))
            self.assertNotIn("pipeline", result)
            self.assertEqual(len(result["batches"]), 3)
            self.assertTrue(all("early_pool" not in row for row in result["batches"]))
