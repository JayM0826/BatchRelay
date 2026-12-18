import ctypes
from threading import Barrier
import unittest
from unittest.mock import mock_open, patch

from batchrelay import resources as r


FIXED = dict(max_agents=8, cpu_limit_percent=0, memory_per_weight_mib=0)


class PoolLimits(unittest.TestCase):
    def test_defaults_and_copy(self):
        original = {}
        limits = r.policy(original)
        self.assertEqual(limits, dict(max_agents=4, max_turns=64, max_revisions=0,
                                      cpu_limit_percent=90, memory_per_weight_mib=256,
                                      reserve_memory_mib=512))
        self.assertEqual(r.policy(limits), limits)
        self.assertEqual(original, {})
        self.assertIsNot(r.policy(limits), limits)

    def test_reject_unknown_and_out_of_bounds_settings(self):
        for invalid in (None, [], True, {"agent_count": 8}):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                r.policy(invalid)
        bounds = dict(max_agents=(1, 8), max_turns=(1, 256), max_revisions=(0, 3),
                      cpu_limit_percent=(0, 100), memory_per_weight_mib=(0, 65536),
                      reserve_memory_mib=(0, 1048576))
        for name, (low, high) in bounds.items():
            for valid in (low, high):
                self.assertEqual(r.policy({name: valid})[name], valid)
            for value in (low - 1, high + 1, True, False, None, 1.0, "1"):
                with self.subTest(name=name, value=value), self.assertRaises(RuntimeError):
                    r.policy({name: value})

    def test_weights_cap_all_jobs_and_allow_eight_single_units(self):
        with (patch.object(r, "_load_percent") as cpu, patch.object(r, "_free_mib") as ram):
            for cap in range(1, 9):
                pool = FIXED | {"max_agents": cap}
                self.assertEqual(r.available(pool, [], 64, 0), cap)
                for used in range(1, 9):
                    free = max(0, cap - used)
                    self.assertEqual(r.available(pool, [used], 64, 0), free)
                    self.assertEqual(r.available(pool, [1] * used, 64, 0), free)
            self.assertEqual(r.available(FIXED, [1, 2, 4], 64, 1), 1)
            cpu.assert_not_called()
            ram.assert_not_called()

    def test_calls_and_reserve_are_hard_limits(self):
        pool = FIXED | {"max_turns": 6}
        self.assertEqual(r.available(pool, [], 9, 1), 8)
        self.assertEqual(r.available(pool, [3], 4, 2), 5)
        for remaining, reserve in ((0, 0), (2, 2), (1, 3), (9, 6)):
            self.assertEqual(r.available(pool, [], remaining, reserve), 0)

    def test_two_turns_admit_two_weight_two_jobs_together(self):
        from batchrelay.modules import _dispatch

        pool = FIXED | {"max_agents": 4}
        self.assertEqual(r.available(pool, [], 3, 1), 4)
        self.assertEqual(r.available(pool, [2], 2, 1), 2)
        self.assertEqual(r.available(pool, [2], 1, 1), 0)
        jobs = {"a": {"weight": 2}, "b": {"weight": 2}}
        rendezvous = Barrier(2, timeout=5)

        def launch(name, cancel):
            rendezvous.wait()
            return name

        finished, peak = _dispatch(pool, list(jobs), jobs, 3, 1, lambda: None, launch)
        self.assertEqual(finished, {"a": "a", "b": "b"})
        self.assertEqual(peak, 2)

    def test_bad_accounting_rejected(self):
        for args in ((None, 3, 1), ([0], 3, 1), ([9], 3, 1), ([True], 3, 1),
                     ([], -1, 0), ([], 1, -1), ([], True, 1), ([], 4, 1.5)):
            with self.subTest(args=args), self.assertRaises(RuntimeError):
                r.available(FIXED, *args)

    def test_cpu_count_pressure_and_recovery(self):
        pool = FIXED | {"cpu_limit_percent": 90}
        with (patch.object(r.os, "sched_getaffinity", return_value=set(range(6)), create=True),
              patch.object(r, "_load_percent", side_effect=[89, 90, 100, OSError(), 20])):
            self.assertEqual(r.available(pool, [2], 12, 0), 4)
            self.assertEqual(r.available(pool, [], 12, 0), 1)
            self.assertEqual(r.available(pool, [1], 12, 0), 0)
            self.assertEqual(r.available(pool, [], 12, 0), 1)
            self.assertEqual(r.available(pool, [1], 12, 0), 5)

    def test_memory_reserve_peak_growth_and_recovery(self):
        pool = FIXED | {"memory_per_weight_mib": 256, "reserve_memory_mib": 512}
        with patch.object(r, "_free_mib", side_effect=[1535, 1536, 100, 0, ValueError(), 2560]):
            self.assertEqual(r.available(pool, [2], 12, 0), 1)
            self.assertEqual(r.available(pool, [2], 12, 0), 2)
            self.assertEqual(r.available(pool, [1], 12, 0), 0)
            self.assertEqual(r.available(pool, [], 12, 0), 1)
            self.assertEqual(r.available(pool, [], 12, 0), 1)
            self.assertEqual(r.available(pool, [], 12, 0), 8)


class HostMeasurements(unittest.TestCase):
    def test_cpu_sample_cached_for_a_second(self):
        r._load_percent.cache_clear()
        self.addCleanup(r._load_percent.cache_clear)
        ticks = [(10, 200), (30, 300), (30, 300), (30, 300)]
        with (patch.object(r.time, "sleep") as sleep, patch.object(r, "_cpu_times", side_effect=ticks)):
            self.assertEqual(r._load_percent(0), 80)
            self.assertEqual(r._load_percent(0), 80)
            sleep.assert_called_once()
            with self.assertRaises(OSError):
                r._load_percent(1)

    def test_linux_aggregate_excludes_guest_ticks(self):
        with (patch.object(r.os, "name", "posix"), patch.object(r.sys, "platform", "linux")):
            record = "cpu  1 2 3 4 5 6 7 8 9 10\ncpu0 1 2 3 4\n"
            with patch("builtins.open", mock_open(read_data=record)):
                self.assertEqual(r._cpu_times(), (9, 36))
            record = "MemFree: 12 kB\nMemAvailable: 2049 kB\n"
            with patch("builtins.open", mock_open(read_data=record)):
                self.assertEqual(r._free_mib(), 2)
            with patch("builtins.open", mock_open(read_data="")):
                for probe in (r._cpu_times, r._free_mib):
                    with self.assertRaises(OSError):
                        probe()

    def test_windows_preserves_64_bit_ticks_and_bytes(self):
        def times(*args):
            for ptr, value in zip(args, [2**40, 2**41, 3]):
                ctypes.cast(ptr, ctypes.POINTER(ctypes.c_uint64))[0] = value
            return 1

        def memory(ptr):
            self.assertEqual(ctypes.cast(ptr, ctypes.POINTER(ctypes.c_uint32))[0], 64)
            ctypes.cast(ptr, ctypes.POINTER(ctypes.c_uint64))[2] = 5 * 1024**3
            return 1

        with (patch.object(r.os, "name", "nt"), patch.object(ctypes, "windll", create=True) as dll):
            dll.kernel32.GetSystemTimes.side_effect = times
            dll.kernel32.GlobalMemoryStatusEx.side_effect = memory
            self.assertEqual(r._cpu_times(), (2**40, 2**41 + 3))
            self.assertEqual(r._free_mib(), 5120)
            dll.kernel32.GetSystemTimes.side_effect = lambda *_: 0
            dll.kernel32.GlobalMemoryStatusEx.side_effect = lambda *_: 0
            for probe in (r._cpu_times, r._free_mib):
                with self.assertRaises(OSError):
                    probe()
