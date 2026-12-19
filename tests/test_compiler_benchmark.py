"""The benchmark owns its temporary directory, even when a native linker is slow."""
from unittest import TestCase
from unittest.mock import Mock, call, patch

from benchmarks import compiler_cache


def locked(code):
    failure = NotADirectoryError() if code == 267 else PermissionError()
    failure.winerror = code
    return failure


class CompilerScratch(TestCase):
    @patch("benchmarks.compiler_cache.time.sleep")
    def test_windows_transient_lock_and_wrapped_error(self, sleep):
        folder = Mock()
        folder.cleanup.side_effect = [locked(5), locked(267), None]
        compiler_cache._cleanup(folder, True)
        self.assertEqual(folder.cleanup.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(.25), call(.5)])

    @patch("benchmarks.compiler_cache.time.sleep")
    def test_only_retry_expected_windows_failures(self, sleep):
        for windows, code in ((False, 5), (True, 112)):
            folder = Mock()
            folder.cleanup.side_effect = locked(code)
            with self.assertRaises(OSError):
                compiler_cache._cleanup(folder, windows)
            folder.cleanup.assert_called_once()
        sleep.assert_not_called()

    @patch("benchmarks.compiler_cache.time.sleep")
    def test_permanent_lock_is_bounded_and_visible(self, sleep):
        folder = Mock()
        folder.cleanup.side_effect = locked(32)
        with self.assertRaisesRegex(RuntimeError, "still in use"):
            compiler_cache._cleanup(folder, True)
        self.assertEqual(folder.cleanup.call_count, 7)
        self.assertEqual(sleep.call_count, 6)
