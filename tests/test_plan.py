from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from batchrelay import __main__ as app
from batchrelay import paos
from batchrelay.graph import waves
from batchrelay.resources import policy


class Preview(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "private-profile.json"
        self.task = dict(goal="private-task", context="private-docs", allowed=["private/"])
        self.plan = dict(repo="example/private", branch="main", revision="a"*40, first=12,
                         context="private-prompt", tests=[["python", "private-test"]],
                         workflows=["private.yml"], tasks=[self.task])

    def preview(self):
        self.file.write_text(json.dumps(self.plan), encoding="utf-8")
        out, err = StringIO(), StringIO()
        with (patch.object(app, "GitHub") as github, patch.object(app, "Codex") as codex,
              patch.object(app, "home") as home, patch.object(app.shutil, "which") as tools,
              patch.object(subprocess, "run") as process, redirect_stdout(out), redirect_stderr(err)):
            app.cli(["plan", str(self.file)])
        for call in (github, codex, home, tools, process):
            call.assert_not_called()
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("private", out.getvalue())
        return json.loads(out.getvalue())

    def test_only_scheduling_data_no_launch_or_credentials(self):
        modules = [
            dict(id="core", goal="private-core", allowed=["private/a/"], weight=2,
                 interfaces=["private-api"], tests=[["python", "private-module-test"]]),
            dict(id="io", goal="private-io", allowed=["private/io"]),
            dict(id="nested", goal="private-nested", allowed=["private/a/x"]),
            dict(id="schema", goal="private-schema", allowed=["private/b"],
                 interfaces=["private-api"], depends_on=["io"]),
        ]
        self.plan.update(pool={"max_agents": 1}, tasks=[self.task | {"modules": modules}, self.task])
        self.assertEqual(self.preview(), {
            "launched": False, "pool": policy({"max_agents": 1}),
            "batches": [
                {"batch": 12, "dependencies": {"core": [], "io": [], "nested": ["core"],
                                              "schema": ["io", "core"]},
                 "waves": [["core", "io"], ["nested", "schema"]],
                 "weights": {"core": 2, "io": 1, "nested": 1, "schema": 1}, "min_turns": 6},
                {"batch": 13, "dependencies": {}, "waves": [], "weights": {}, "min_turns": 3},
            ],
        })

    def test_legacy_profile_has_no_module_pool(self):
        self.assertIsNone(self.preview()["pool"])

    def test_paos_budget_and_default_limits(self):
        self.plan.update(adapter="paos", repo="JayM0826/PAOS", tests=[])
        self.task["allowed"].extend(paos.CHECKPOINTS)
        self.task["modules"] = [dict(id="one", goal="private-module", allowed=["private/"])]
        result = self.preview()
        self.assertEqual(result["pool"], policy({}))
        self.assertEqual(result["batches"][0]["min_turns"], 4)
        self.plan["pool"] = {"max_turns": 3}
        with self.assertRaisesRegex(RuntimeError, "budget"):
            self.preview()

    def test_run_rejects_missing_checkpoint_before_any_remote_access(self):
        self.plan.update(adapter="paos", repo="JayM0826/PAOS", tests=[])
        self.file.write_text(json.dumps(self.plan), encoding="utf-8")
        with patch.object(app, "GitHub") as github, self.assertRaisesRegex(RuntimeError, "checkpoint"):
            app.cli(["run", str(self.file), "--through", "12"])
        github.assert_not_called()

    def test_doctor_counts_first_batch_combined_checks_without_running_them(self):
        self.plan.update(adapter="paos", repo="JayM0826/PAOS")
        self.task["allowed"].extend(paos.CHECKPOINTS)
        first = dict(id="one", goal="edit", allowed=["private/"],
                     tests=[paos.TESTS[0], self.plan["tests"][0], ["python", "module-test"]])
        later = first | {"tests": [["python", "later-test"], ["python", "extra-test"]]}
        self.plan["tasks"] = [self.task | {"modules": [module]} for module in (first, later)]
        self.file.write_text(json.dumps(self.plan), encoding="utf-8")
        out = StringIO()
        checkout = Mock(spec=["path", "assert_clean"])
        with (patch.object(app, "GitHub"), patch.object(app, "Codex") as codex,
              patch.object(app, "home", return_value=self.file.parent),
              patch.object(app, "resolve_codex", return_value=sys.executable),
              patch.object(app.shutil, "which", return_value=sys.executable),
              patch.object(app.Engine, "prepare", return_value=(checkout, {}, ["ci"])),
              patch.object(app, "run_test") as probe, redirect_stdout(out)):
            codex.return_value.probe.return_value = "0.179.0"
            app.cli(["doctor", str(self.file)])
        self.assertEqual(json.loads(out.getvalue())["codex_version"], "0.179.0")
        self.assertEqual(json.loads(out.getvalue())["test_groups"], len(paos.TESTS) + 2)
        probe.assert_called_once()
        codex.assert_called_once_with(sys.executable)
        self.assertEqual(probe.call_args.args[0], sys.executable)
        self.assertEqual(probe.call_args.args[2], ["python", "-I", "-B", "-c", app._SANDBOX_PROBE])

    def test_sandbox_probe_requires_external_scratch_and_read_only_checkout(self):
        scratch = self.file.parent
        with (patch.dict(os.environ, {"TEMP": str(scratch)}),
              patch.object(Path, "cwd", return_value=scratch / "src"),
              patch.object(Path, "open", side_effect=PermissionError)):
            exec(app._SANDBOX_PROBE)
            with patch.object(Path, "cwd", return_value=scratch):
                with self.assertRaisesRegex(RuntimeError, "scratch"):
                    exec(app._SANDBOX_PROBE)
            with patch.object(Path, "open"), self.assertRaisesRegex(RuntimeError, "Writable"):
                exec(app._SANDBOX_PROBE)

    def test_run_and_recover_stop_before_claim_if_probe_fails(self):
        self.file.write_text(json.dumps(self.plan), encoding="utf-8")
        with (patch.object(app, "GitHub"), patch.object(app, "Codex") as codex,
              patch.object(app, "home", return_value=self.file.parent),
              patch.object(app, "resolve_codex", return_value=sys.executable),
              patch.object(app.shutil, "which", return_value=sys.executable),
              patch.object(app.Engine, "prepare") as prepare):
            codex.return_value.probe.side_effect = RuntimeError("Codex login check failed")
            for command in ("run", "recover"):
                with self.assertRaisesRegex(RuntimeError, "login"):
                    app.cli([command, str(self.file), "--through", "12"])
            prepare.assert_not_called()
            self.assertFalse((self.file.parent / "runs" / "example" / "private" / "12").exists())

    def test_offline_entrypoint_rejects_cycle_without_echoing_profile(self):
        self.task["modules"] = [dict(id="one", goal="private-module",
                                     allowed=["private/"], depends_on=["one"])]
        self.file.write_text(json.dumps(self.plan), encoding="utf-8")
        result = subprocess.run([sys.executable, "-B", "-m", "batchrelay", "plan", str(self.file)],
                                cwd=Path(__file__).resolve().parents[1], capture_output=True,
                                text=True, timeout=15)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("cycle", result.stderr)
        self.assertNotIn("private", result.stderr)

    def test_waves_validate_entire_graph_and_preserve_order(self):
        self.assertEqual(waves({}), [])
        deps = {"d": ("c", "b"), "c": ("a",), "a": (), "b": ("a",), "e": ()}
        self.assertEqual(waves(deps), [["a", "e"], ["c", "b"], ["d"]])
        for bad in ({"a": ("b",)}, {"a": (), "b": ("a", "a")},
                    {"a": (), "b": ("c",), "c": ("b",)}):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                waves(bad)
