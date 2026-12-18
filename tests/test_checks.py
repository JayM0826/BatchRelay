"""Check sandbox construction and cleanup without requiring a Codex login."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch

from batchrelay import checks


class CheckTests(unittest.TestCase):
    def test_one_private_writable_directory_per_test_even_on_failure(self):
        roots = []

        def inspect(args, cwd, safe, check, timeout):
            scratch = Path(safe["TMP"])
            self.assertTrue(scratch.is_dir())
            self.assertNotIn(scratch, roots)
            self.assertFalse(scratch.is_relative_to(cwd))
            self.assertEqual(safe["TEMP"], safe["TMP"])
            self.assertEqual(safe["TMPDIR"], safe["TMP"])
            self.assertNotIn("GITHUB_TOKEN", safe)
            profile = tomllib.loads(args[args.index("-c") + 1])
            selected = args[args.index("--permission-profile") + 1]
            self.assertEqual(profile["permissions"][selected], {
                "filesystem": {":root": "read", scratch.as_posix(): "write"},
                "network": {"enabled": False},
            })
            self.assertIn("--include-managed-config", args)
            self.assertEqual(args[args.index("--") + 1:], [sys.executable, "test.py", "a b"])
            roots.append(scratch)
            (scratch / "artifact").write_text("fixture")
            if len(roots) == 2:
                raise RuntimeError("failed test")

        with TemporaryDirectory() as directory, patch.dict(os.environ, GITHUB_TOKEN="omit"), \
                patch.object(checks, "_run", side_effect=inspect):
            args = ("codex", Path(directory), ["python", "test.py", "a b"], lambda: None, 10)
            checks.run_test(*args)
            self.assertFalse(roots[0].exists())
            with self.assertRaisesRegex(RuntimeError, "failed test"):
                checks.run_test(*args)
            self.assertFalse(roots[1].exists())

    def test_refuses_checkout_binary_and_does_not_launch_when_cancelled(self):
        def cancel():
            raise RuntimeError("cancelled")

        with TemporaryDirectory() as directory, patch.object(checks, "_run") as run:
            path = Path(directory)
            with patch.object(checks.shutil, "which", return_value=str(path / "cmd")), \
                    self.assertRaisesRegex(RuntimeError, "outside the checkout"):
                checks.run_test("codex", path, ["cmd"], lambda: None, 10)
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                checks.run_test("codex", path, ["python"], cancel, 10)
            run.assert_not_called()
