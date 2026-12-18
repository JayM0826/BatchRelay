"""Offline tests for real subprocess I/O and the Codex JSONL protocol."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from batchrelay.codex import Codex, _environment, _Turn


class CodexTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.client = Codex(sys.executable)
        self.tid = str(uuid4())
        self.started = {"type": "thread.started", "thread_id": self.tid}
        self.events = [
            self.started,
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "phase": "commentary",
                                                 "text": "ignore me"}},
            {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer",
                                                 "text": "完成"}},
            {"type": "turn.completed"},
        ]
        self.ids = []

    def invoke(self, events, trailer="", expected=None, check=lambda: None):
        lines = "".join(json.dumps(e) + "\n" for e in events)
        code = ("import sys,time\nassert sys.stdin.buffer.read()==b'--resume\\nask'\n"
                f"print({lines!r},end='',flush=True)\n{trailer}\n")
        with patch.object(self.client, "_command", return_value=[sys.executable, "-I", "-c", code]):
            return self.client.run(self.root, "--resume\nask", False, expected,
                                   self.ids.append, check, 30)

    def test_preflight_uses_worker_environment_and_never_sends_a_prompt(self):
        with (patch.dict(os.environ, {"GH_TOKEN": "private", "CODEX_HOME": "login-home"}),
              patch("batchrelay.codex.subprocess.run") as run):
            run.return_value = subprocess.CompletedProcess([], 0, b"codex-cli 0.179.0\r\n")
            self.assertEqual(self.client.probe(), "0.179.0")
            for call in run.call_args_list:
                self.assertEqual(call.kwargs["env"], _environment())
                self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
                self.assertNotIn("GH_TOKEN", call.kwargs["env"])
                self.assertEqual(call.args[0][0], str(Path(sys.executable).resolve()))
                self.assertNotIn("-", call.args[0])
            commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[1][-2:], ["features", "list"])
        self.assertEqual(commands[-1][-2:], ["login", "status"])
        for index, mode in ((2, "read-only"), (3, "workspace-write")):
            self.assertEqual(commands[index][-1], "--help")
            self.assertIn(mode, commands[index])
            self.assertEqual("resume" in commands[index], index == 3)
            self.assertEqual(commands[index].count("--disable"), commands[1].count("--disable"))

    def test_preflight_fails_closed_without_leaking_private_output(self):
        ok = subprocess.CompletedProcess([], 0, b"codex-cli 0.179.0")
        bad = subprocess.CompletedProcess([], 2, b"private", b"private")
        for index, stage in enumerate(("version", "feature flags", "exec", "exec resume", "login")):
            with self.subTest(stage=stage), patch("batchrelay.codex.subprocess.run",
                                                  side_effect=[ok] * index + [bad]):
                with self.assertRaisesRegex(RuntimeError, f"^Codex {stage} check failed$"):
                    self.client.probe()
        for issue in (subprocess.CompletedProcess([], 0, b"private"),
                      subprocess.TimeoutExpired("private", 25), OSError("private")):
            with patch("batchrelay.codex.subprocess.run", side_effect=[issue]):
                with self.assertRaises(RuntimeError) as error:
                    self.client.probe()
                self.assertNotIn("private", str(error.exception))

    def test_new_and_resumed_commands(self):
        fresh = self.client._command(self.root, False, None)
        resumed = self.client._command(self.root, True, self.tid)
        self.assertNotIn("resume", fresh)
        self.assertIn("read-only", fresh)
        self.assertIn("workspace-write", resumed)
        self.assertIn('sandbox_mode="workspace-write"', resumed[resumed.index("resume"):])
        self.assertEqual(resumed[-2:], [self.tid, "-"])
        for command in (fresh, resumed):
            self.assertIn("--ignore-user-config", command)
            self.assertIn('approval_policy="never"', command)
            self.assertFalse(any("danger" in arg for arg in command))
        for bad_id in ("--last", "", "bad", "." * 36):
            with self.assertRaises(RuntimeError):
                self.client._command(self.root, True, bad_id)
        (self.root / ".codex").mkdir()
        (self.root / ".codex" / "config.toml").touch()
        with self.assertRaises(RuntimeError):
            self.client._command(self.root, True, self.tid)

    def test_secrets_and_parent_session_not_forwarded(self):
        with patch.dict(os.environ, {"GH_TOKEN": "secret", "OPENAI_API_KEY": "secret",
                                     "CODEX_THREAD_ID": "parent", "CODEX_HOME": "login-home"}):
            env = _environment()
        self.assertEqual(env["CODEX_HOME"], "login-home")
        self.assertFalse({"GH_TOKEN", "OPENAI_API_KEY", "CODEX_THREAD_ID"} & env.keys())
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")

    def test_reports_verified_thread_and_final_only(self):
        self.assertEqual(self.invoke(self.events), (self.tid, "完成"))
        self.assertEqual(self.invoke(self.events, expected=self.tid), (self.tid, "完成"))
        self.assertEqual(self.ids, [self.tid] * 2)

    def test_turn_scratch_is_private_and_removed_even_on_failure(self):
        observed = []

        def inspect(args, cwd, env, *_):
            paths = {Path(env[key]) for key in ("TMP", "TEMP", "TMPDIR")}
            self.assertEqual(len(paths), 1)
            scratch = paths.pop()
            self.assertTrue(scratch.is_dir())
            self.assertFalse(scratch.is_relative_to(cwd.resolve()))
            self.assertNotIn(scratch, observed)
            observed.append(scratch)
            value = json.dumps(str(scratch), ensure_ascii=False)
            self.assertIn(f"sandbox_workspace_write.writable_roots=[{value}]", args)
            self.assertIn("sandbox_workspace_write.network_access=false", args)
            self.assertIn("sandbox_workspace_write.exclude_slash_tmp=true", args)
            self.assertIn("sandbox_workspace_write.exclude_tmpdir_env_var=true", args)
            for key in ("TMP", "TEMP", "TMPDIR"):
                self.assertIn(f"shell_environment_policy.set.{key}={value}", args)
            (scratch / "result").write_text("private")
            if len(observed) == 2:
                raise RuntimeError("interrupted")
            return self.tid, "ok"

        with patch.object(self.client, "_execute", side_effect=inspect):
            for_resume = (self.root, "try", True, self.tid, self.ids.append, lambda: None, 30)
            self.assertEqual(self.client.run(*for_resume), (self.tid, "ok"))
            self.assertFalse(observed[0].exists())
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.client.run(*for_resume)
            self.assertFalse(observed[1].exists())
        readonly = self.client._command(self.root, False, None)
        self.assertFalse(any("writable_roots" in arg for arg in readonly))

    def test_refuses_temp_root_inside_checkout(self):
        with patch("tempfile.gettempdir", return_value=str(self.root)), \
                patch("subprocess.Popen") as popen:
            with self.assertRaisesRegex(RuntimeError, "outside the checkout"):
                self.client.run(self.root, "try", True, self.tid, self.ids.append, lambda: None, 30)
            popen.assert_not_called()

    def test_wrong_thread_never_acknowledged(self):
        with self.assertRaises(RuntimeError):
            _Turn(str(uuid4()), self.ids.append).event(json.dumps(self.started).encode())
        self.assertEqual(self.ids, [])

    def test_incomplete_ambiguous_and_failed_turns(self):
        for events, code in (
            (self.events[:1], 1),
            (self.events[:-1], 0),
            (self.events[:3] + self.events[-1:], 0),
            (self.events[:2] + [self.started], 0),
            (self.events + self.events, 0),
            (self.events, 1),
            (self.events[:2] + [b"secret"], 0),
            (self.events[:2] + [{"type": "turn.failed", "message": "secret"}], 0),
        ):
            with self.subTest(events=events, code=code):
                with self.assertRaises(RuntimeError) as caught:
                    turn = _Turn(None, self.ids.append)
                    for event in events:
                        turn.event(event if isinstance(event, bytes) else json.dumps(event).encode())
                    turn.finish(code)
                self.assertNotIn("secret", str(caught.exception))
        self.assertTrue(self.ids)

    def test_cancel_silent_child_after_durable_callback(self):
        def check():
            if self.ids:
                raise RuntimeError("cancelled")

        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            self.invoke([self.started], "time.sleep(30)", check=check)
        self.assertEqual(self.ids, [self.tid])

    def test_expired_budget_does_not_start_cli(self):
        with patch("subprocess.Popen") as popen:
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                self.client.run(self.root, "test", False, None, self.ids.append, lambda: None, 0)
            popen.assert_not_called()
