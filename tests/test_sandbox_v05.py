"""Offline regression tests for Windows scratch isolation and restricted tests."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock
from types import SimpleNamespace
import tomllib
import unittest
from unittest.mock import Mock, patch

from batchrelay import checks, testgate
from benchmarks import sandbox_probe


class SandboxIsolation(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.checkout = base / "checkout"
        self.checkout.mkdir()
        self.root = base / "user-state"
        self.enterContext(patch.object(checks, "home", return_value=self.root))

    def test_policy_is_optional_strict_and_checked_against_each_batch(self):
        self.assertNotIn("read_only", testgate.validate_policy({}))
        policy = {"read_only": [3, 2]}
        result = testgate.validate_groups(policy, 3)
        policy["read_only"].clear()
        self.assertEqual(result["read_only"], [2, 3])
        for bad in (None, False, 1, "1", [True], [1.0], [1, 1], [-1], [0], [4]):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                testgate.validate_groups({"read_only": bad}, 3)

    def test_windows_group_splits_writers_and_keeps_approved_readers_parallel(self):
        indices = [1, 2, 3, 4, 5, 6]
        read_only = [1, 2, 4, 5]
        settings = {"workers": 6, "parallel_groups": [indices],
                    "read_only": read_only, "early": [1, 2, 3]}
        engine = SimpleNamespace(exe="codex", test=checks.run_test,
                                 p={"test_seconds": 5, "test_policy": settings})
        j = SimpleNamespace(n=16, data={"head": "tip"}, check=lambda: None)
        repo = SimpleNamespace(path=self.checkout, assert_clean=Mock())
        observed = set()
        roots = set()
        lock = Lock()
        barrier = Barrier(2, timeout=10)

        def inspect(args, cwd, safe, check, timeout):
            i = int(args[-1])
            profile = tomllib.loads(args[args.index("-c") + 1])
            name = args[args.index("--permission-profile") + 1]
            scratch = Path(safe["TEMP"])
            fs = {":root": "read"}
            if i not in read_only:
                fs[scratch.as_posix()] = "write"
            self.assertEqual(profile["permissions"][name],
                             {"filesystem": fs, "network": {"enabled": False}})
            self.assertEqual(safe["TMP"], safe["TMPDIR"])
            self.assertEqual(safe["TEMP"], safe["TMP"])
            with lock:
                self.assertNotIn(scratch, roots)
                roots.add(scratch)
                if i > 3:
                    self.assertIn(3, observed)
                if i not in read_only:
                    self.assertEqual(observed, set(range(1, i)))
            if i in read_only:
                barrier.wait()
            with lock:
                observed.add(i)

        commands = [["python", "-B", str(i)] for i in indices]
        with (patch.object(checks, "_WINDOWS", True),
              patch.object(checks, "_try_lock", return_value=True),
              patch.object(checks, "_run", side_effect=inspect),
              redirect_stdout(StringIO())):
            self.assertEqual(testgate.run_groups(engine, j, repo, commands, scope="early"),
                             [1, 2, 3])
            observed.clear()
            self.assertEqual(testgate.run_groups(engine, j, repo, commands), indices)
        self.assertEqual(len(roots), 9)
        self.assertFalse(any(path.exists() for path in roots))

    def test_windows_admission_can_be_stopped_and_times_out_without_launch(self):
        visits = 0

        def stop():
            nonlocal visits
            visits += 1
            if visits > 1:
                raise RuntimeError("operator stop")

        with (patch.object(checks, "_WINDOWS", True),
              patch.object(checks, "_try_lock", return_value=False),
              patch.object(checks, "_run") as launch):
            with self.assertRaisesRegex(RuntimeError, "operator stop"):
                checks.run_test("codex", self.checkout, ["python"], stop, 10)
            with self.assertRaisesRegex(RuntimeError, "admission timed out"):
                checks.run_test("codex", self.checkout, ["python"], lambda: None, 0)
            launch.assert_not_called()

    def test_invalid_grant_and_lock_placement_fail_closed(self):
        args = ("codex", self.checkout, ["python"], lambda: None, 5)
        with (patch.object(checks, "_WINDOWS", True),
              patch.object(checks, "_run") as launch):
            with self.assertRaisesRegex(RuntimeError, "Invalid sandbox access"):
                checks.run_test(*args, read_only=1)
            with (patch.object(checks, "home", return_value=self.checkout / "sub"),
                  self.assertRaisesRegex(RuntimeError, "inside checkout")):
                checks.run_test(*args)
            self.assertFalse((self.checkout / "sub").exists())
            (self.root / "sandbox.lock").mkdir(parents=True)
            with self.assertRaisesRegex(RuntimeError, "Invalid sandbox lock"):
                checks.run_test(*args)
            launch.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "native Windows byte range locks")
    def test_multiple_module_calls_never_share_the_writable_window(self):
        started = Barrier(6, timeout=10)
        queued = Event()
        lock = Lock()
        active = peak = calls = 0
        real_lock = checks._try_lock

        def observe(stream, read_only):
            granted = real_lock(stream, read_only)
            if not granted:
                queued.set()
            return granted

        def execute(*args):
            nonlocal active, peak, calls
            with lock:
                calls += 1
                active += 1
                peak = max(peak, active)
            self.assertTrue(queued.wait(10))
            with lock:
                active -= 1

        def run(_):
            started.wait()
            checks.run_test("codex", self.checkout, ["python"], lambda: None, 15)

        with (patch.object(checks, "_try_lock", side_effect=observe),
              patch.object(checks, "_run", side_effect=execute),
              ThreadPoolExecutor(max_workers=6) as pool):
            list(pool.map(run, range(6)))
        self.assertEqual((calls, peak, active), (6, 1, 0))

    @unittest.skipUnless(os.name == "nt", "native Windows byte range locks")
    def test_lock_excludes_another_process_then_releases_after_exception(self):
        code = """
import errno, msvcrt, sys
with open(sys.argv[1], 'a+b') as stream:
    stream.seek(0)
    try:
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 8)
    except OSError as exc:
        if exc.errno != errno.EACCES:
            raise
        sys.exit(7)
"""
        def attempt():
            return subprocess.run([sys.executable, "-I", "-B", "-c", code,
                                   str(self.root / "sandbox.lock")],
                                  timeout=15, capture_output=True).returncode

        for ro in (True, False):
            with self.assertRaisesRegex(RuntimeError, "failed check"):
                with checks._slot(self.checkout, ro, lambda: None, 10):
                    self.assertEqual(attempt(), 7)
                    raise RuntimeError("failed check")
            self.assertEqual(attempt(), 0)

    def test_probe_totals_survive_individual_failures_without_leaking_details(self):
        with patch.object(sandbox_probe, "run_test", side_effect=RuntimeError("secret")) as run:
            result = sandbox_probe.measure("codex", 3, 2)
        self.assertEqual(run.call_count, 6)
        self.assertEqual((result["passed"], result["failed"]), (0, 6))
        self.assertNotIn("secret", str(result))
        with patch.object(sandbox_probe, "run_test") as run:
            result = sandbox_probe.measure("codex", 2, 1, True)
        self.assertEqual(result["passed"], 2)
        self.assertTrue(all(args.kwargs == {"read_only": True} for args in run.call_args_list))
