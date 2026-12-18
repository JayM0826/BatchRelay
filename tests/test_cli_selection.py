"""Offline CLI selection checks. No executable is launched."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from batchrelay.codex import Codex, resolve_codex


class TestCLISelection(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("BATCHRELAY_CODEX", None)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.native = Path(sys.executable).resolve()
        self.lookup = "codex.exe" if os.name == "nt" else "codex"

    def test_unset_uses_native_path_lookup(self):
        with patch("batchrelay.codex.shutil.which", return_value=sys.executable) as which:
            self.assertEqual(resolve_codex(), str(self.native))
            which.assert_called_once_with(self.lookup)
        with patch("batchrelay.codex.shutil.which", return_value=None), \
                self.assertRaises(RuntimeError):
            resolve_codex()

    def test_explicit_native_path_wins_without_path_lookup(self):
        os.environ["BATCHRELAY_CODEX"] = sys.executable
        with patch("batchrelay.codex.shutil.which", return_value=None) as which:
            self.assertEqual(resolve_codex(), str(self.native))
            which.assert_not_called()

    def assert_rejected(self, value):
        os.environ["BATCHRELAY_CODEX"] = str(value)
        # Even a working alternative on PATH must not rescue a bad operator pin.
        with patch("batchrelay.codex.shutil.which", return_value=sys.executable) as which:
            with self.assertRaises(RuntimeError):
                resolve_codex()
            which.assert_not_called()

    def test_invalid_explicit_paths_never_fall_back(self):
        try:
            relative = os.path.relpath(self.native)
        except ValueError:  # Different Windows drives.
            relative = self.lookup
        for value in ("", " ", relative, self.root, self.root / self.lookup):
            with self.subTest(value=value):
                self.assert_rejected(value)
        for suffix in (".cmd", ".BAT"):
            wrapper = self.root / ("codex" + suffix)
            wrapper.touch(mode=0o755)
            with self.subTest(suffix=suffix):
                self.assert_rejected(wrapper)

    @unittest.skipIf(os.name == "nt", "POSIX executable bit")
    def test_non_executable_regular_file_is_refused(self):
        candidate = self.root / "codex"
        candidate.touch(mode=0o600)
        self.assert_rejected(candidate)

    def symlink(self, name, target):
        alias = self.root / name
        try:
            alias.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("File symlinks unavailable on this host")
        return alias

    def test_native_symlink_resolves_to_absolute_target(self):
        os.environ["BATCHRELAY_CODEX"] = str(self.symlink(self.lookup, self.native))
        self.assertEqual(resolve_codex(), str(self.native))

    def test_native_looking_symlink_cannot_hide_batch_wrapper(self):
        for suffix in (".CMD", ".bat"):
            wrapper = self.root / ("wrapper" + suffix)
            wrapper.touch(mode=0o755)
            with self.subTest(suffix=suffix):
                alias = self.symlink(suffix[1:] + "-" + self.lookup, wrapper.name)
                self.assert_rejected(alias)

    def test_explicit_executable_inside_checkout_still_refused(self):
        os.environ["BATCHRELAY_CODEX"] = str(self.native)
        client = Codex(resolve_codex())
        with self.assertRaises(RuntimeError):
            client._command(self.native.parent, False, None)
