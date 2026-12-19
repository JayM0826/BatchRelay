import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from batchrelay import resources
from batchrelay.capacity import Capacity


FIXED = {"cpu_limit_percent": 0, "memory_per_weight_mib": 0}


def deadline(queued=None, cancel=None):
    limit = time.monotonic() + 5

    def check():
        if queued is not None:
            queued.set()
        if cancel is not None and cancel.is_set():
            raise RuntimeError("cancelled")
        if time.monotonic() >= limit:
            raise TimeoutError("Admission did not make progress")

    return check


class PipelineCapacity(unittest.TestCase):
    def test_eight_threads_share_all_slots_across_retries(self):
        gate = Capacity(FIXED | {"max_agents": 8})
        full = threading.Barrier(8, timeout=5)

        def retry(index):
            for attempt in range(3):
                with gate.slot(1, deadline(), early=index % 2 == 0):
                    full.wait()
                    self.assertEqual(gate.peak, 8)

        with ThreadPoolExecutor(8) as workers:
            list(workers.map(retry, range(8)))
        with gate.slot(8, deadline()):
            self.assertEqual(gate.peak, 8)

    def test_mixed_batches_share_weight_and_count(self):
        gate = Capacity(FIXED | {"max_agents": 4})
        rendezvous = threading.Barrier(3, timeout=5)

        def work(weight, early):
            with gate.slot(weight, deadline(), early=early):
                rendezvous.wait()
                self.assertEqual(gate.peak, 3)

        with ThreadPoolExecutor(3) as workers:
            tasks = [workers.submit(work, w, bg) for w, bg in [(2, True), (1, True), (1, False)]]
            for task in tasks:
                task.result()
        self.assertEqual(gate.peak, 3)

    def test_background_leaves_a_unit_for_foreground(self):
        gate = Capacity(FIXED | {"max_agents": 3})
        queued, entered = threading.Event(), threading.Event()

        def early():
            with gate.slot(1, deadline(queued), early=True):
                entered.set()

        with ThreadPoolExecutor(1) as workers:
            with gate.slot(2, deadline(), early=True):
                waiting = workers.submit(early)
                self.assertTrue(queued.wait(5))
                with gate.slot(1, deadline()):
                    self.assertFalse(entered.is_set())
            waiting.result()
        self.assertTrue(entered.is_set())
        self.assertEqual(gate.peak, 2)

    def test_foreground_first_fifo_and_overweight_exclusive(self):
        gate = Capacity(FIXED | {"max_agents": 2})
        order = []

        def visit(name, weight, early, queued):
            with gate.slot(weight, deadline(queued), early=early):
                order.append(name)

        with ThreadPoolExecutor(4) as workers:
            tasks = []
            with gate.slot(2, deadline()):
                for args in (("early1", 1, True), ("first", 8, False),
                             ("early2", 1, True), ("second", 2, False)):
                    ready = threading.Event()
                    tasks.append(workers.submit(visit, *args, ready))
                    self.assertTrue(ready.wait(5))
            for task in tasks:
                task.result()
        self.assertEqual(order, ["first", "second", "early1", "early2"])
        self.assertEqual(gate.peak, 1)

    def test_cancel_waiting_head_unblocks_smaller_job_without_release(self):
        gate = Capacity(FIXED | {"max_agents": 2})
        queued, cancel = threading.Event(), threading.Event()

        def heavy():
            with gate.slot(2, deadline(queued, cancel)):
                self.fail("Cancelled heavy job ran")

        with ThreadPoolExecutor(1) as workers:
            with gate.slot(1, deadline()):
                heavy_job = workers.submit(heavy)
                self.assertTrue(queued.wait(5))
                cancel.set()
                with self.assertRaisesRegex(RuntimeError, "cancelled"):
                    heavy_job.result(timeout=3)
                with gate.slot(1, deadline()):
                    self.assertEqual(gate.peak, 2)

    def test_shrinking_limit_keeps_holders_and_rejects_impossible_early_waiter(self):
        gate = Capacity(FIXED | {"max_agents": 3})
        queued = threading.Event()

        def early():
            with gate.slot(2, deadline(queued), early=True):
                self.fail("Early job exceeded reduced ceiling")

        with ThreadPoolExecutor(1) as workers:
            with gate.slot(2, deadline()):
                waiting = workers.submit(early)
                self.assertTrue(queued.wait(5))
                gate.set_limit(1)
                with self.assertRaisesRegex(RuntimeError, "foreground"):
                    waiting.result(timeout=3)
                self.assertEqual(gate.peak, 1)
        with gate.slot(8, deadline()):
            self.assertEqual(gate.peak, 1)
        gate.set_limit(8)
        with self.assertRaises(RuntimeError):
            with gate.slot(3, deadline(), early=True):
                self.fail("Effective limit exceeded original plan")

    def test_host_pressure_rechecked_and_recovers(self):
        gate = Capacity(FIXED | {"max_agents": 4, "memory_per_weight_mib": 1,
                                 "reserve_memory_mib": 0})
        with patch.object(resources, "_free_mib", side_effect=[OSError(), 1, 3]) as sensor:
            with gate.slot(2, deadline()):
                with gate.slot(1, deadline(), early=True):
                    self.assertEqual(gate.peak, 2)
            self.assertEqual(sensor.call_count, 3)

    def test_lighter_foreground_cannot_bypass_queued_heavy_request(self):
        gate = Capacity(FIXED | {"max_agents": 3})
        heavy_queued, cancel = threading.Event(), threading.Event()

        def heavy():
            with gate.slot(3, deadline(heavy_queued, cancel)):
                self.fail("Heavy job overlapped another holder")

        with ThreadPoolExecutor(1) as workers:
            with gate.slot(1, deadline()):
                job = workers.submit(heavy)
                self.assertTrue(heavy_queued.wait(5))
                polls = 0
                timeout = deadline()

                def check():
                    nonlocal polls
                    timeout()
                    polls += 1
                    if polls == 3:
                        cancel.set()

                with gate.slot(1, check):
                    self.assertTrue(cancel.is_set())
                with self.assertRaisesRegex(RuntimeError, "cancelled"):
                    job.result(timeout=3)

    def test_probe_cancel_and_body_failures_do_not_leak_on_retry(self):
        gate = Capacity(FIXED | {"max_agents": 1})
        with patch.object(resources, "available", side_effect=RuntimeError("probe")):
            with self.assertRaisesRegex(RuntimeError, "probe"), gate.slot(1, deadline()):
                self.fail("Probe error ignored")
        cancel = threading.Event()

        def interrupted(*args, **kwargs):
            cancel.set()
            return 1

        with patch.object(resources, "available", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                with gate.slot(1, deadline(cancel=cancel)):
                    self.fail("Late cancellation ignored")
        with self.assertRaisesRegex(RuntimeError, "worker"), gate.slot(1, deadline()):
            raise RuntimeError("worker")
        with gate.slot(1, deadline()):
            self.assertEqual(gate.peak, 1)

    def test_reject_invalid_counts_and_flags(self):
        gate = Capacity(FIXED)
        for value in (0, -1, 9, 1.0, True, None):
            with self.subTest(value=value):
                with self.assertRaises(RuntimeError):
                    gate.set_limit(value)
                with self.assertRaises(RuntimeError), gate.slot(value, deadline()):
                    self.fail("Invalid weight accepted")
        with self.assertRaises(RuntimeError), gate.slot(1, deadline(), early=1):
            self.fail("Invalid priority accepted")
        self.assertEqual(gate.peak, 0)
