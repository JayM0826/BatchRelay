import json
import random
import unittest

from batchrelay.analysis import analyze, concurrency_metrics


def event(t, kind, **fields):
    return dict(t=t, kind=kind, **fields)


def span(ident, kind, start, end, ok=True, **fields):
    return [event(start, kind + "_start", span=ident, **fields),
            event(end, kind + "_end", span=ident, ok=ok, **fields)]


class ConcurrencyTests(unittest.TestCase):
    def test_full_eight_worker_window_counts_overlap_once(self):
        intervals = [(1200.123, 1200.873, f"m{i}") for i in range(8)]
        data = concurrency_metrics(intervals, 8)
        self.assertEqual(data["peak_workers"], 8)
        self.assertEqual(data["avg_workers"], 8)
        self.assertEqual(data["agent_s"], 6)
        self.assertEqual(data["overlap_s"], .75)
        self.assertEqual(data["overlap_ratio"], 1)
        self.assertEqual(data["utilization"], 1)
        self.assertEqual(data["histogram_s"], {"0": 0, "8": .75})

    def test_three_way_overlap_gaps_and_simultaneous_handoff(self):
        # 0..1, 1..2, 2..3, 3..4, 4..5, 5..6, 6..8, 8..10
        #    1     2     3     2     1     1     0      1
        intervals = [(1, 4, "b"), (0, 5, "a"), (2, 3, "c"), (5, 6, "d"), (8, 10, "e")]
        expected = dict(peak_workers=3, worker_window_s=10, overlap_s=3, overlap_ratio=.3,
                        agent_s=12, avg_workers=1.2, utilization=.4,
                        histogram_s={"0": 2, "1": 5, "2": 2, "3": 1},
                        worker_s={"a": 5, "b": 3, "c": 1, "d": 1, "e": 2})
        self.assertEqual(concurrency_metrics(intervals, 3), expected)
        events = []
        for i, (start, end, name) in enumerate(intervals, 1):
            events.extend(span(i, "turn", start, end, role="worker", module=name))
        metrics, timeline = analyze(sorted(events, key=lambda item: item["t"]), 3)
        self.assertEqual(metrics, expected | {"role_s": {"worker": 12}})
        self.assertEqual([s["workers"] for s in timeline["segments"]], [1, 2, 3, 2, 1, 1, 0, 1])
        self.assertEqual(timeline["segments"][-2], dict(start_s=6, end_s=8, workers=0))

    def test_empty_zero_and_unknown_limit_have_no_invented_ratios(self):
        for intervals in ([], [(2, 2, "short")]):
            data = concurrency_metrics(intervals, 8)
            self.assertEqual(data["peak_workers"], 0)
            self.assertEqual(data["histogram_s"], {"0": 0})
            for field in ("avg_workers", "overlap_ratio", "utilization"):
                self.assertIsNone(data[field])
        self.assertIsNone(concurrency_metrics([(1, 2, "a")], 0)["utilization"])
        for start, end in ((2, 1), (0, float("inf")), (float("nan"), 2)):
            with self.assertRaises(ValueError):
                concurrency_metrics([(start, end, "a")], 1)

    def test_repeated_names_and_same_time_edges(self):
        data = concurrency_metrics([(1, 2, "a"), (2, 3, "a"), (2, 2, "b")], 1)
        self.assertEqual(data["peak_workers"], 1)
        self.assertEqual(data["overlap_s"], 0)
        self.assertEqual(data["worker_s"], {"a": 2, "b": 0})
        self.assertEqual(data["utilization"], 1)

    def test_sampled_histogram_and_integral_agree_with_discrete_clock(self):
        rng = random.Random(42)
        for n in range(1, 33):
            intervals = [(start, start + rng.randrange(1, 8), str(i))
                         for i, start in enumerate(rng.choices(range(20), k=n))]
            counts = [sum(a <= t < b for a, b, _ in intervals)
                      for t in range(min(a for a, _, _ in intervals), max(b for _, b, _ in intervals))]
            data = concurrency_metrics(intervals, n)
            self.assertEqual(data["agent_s"], sum(counts))
            self.assertEqual(data["peak_workers"], max(counts))
            self.assertEqual(data["overlap_s"], sum(c >= 2 for c in counts))
            self.assertEqual(data["histogram_s"], {str(c): counts.count(c) for c in {0, *counts}})


class EventTests(unittest.TestCase):
    def test_nesting_role_times_failures_and_allowlisted_fields(self):
        events = (span(1, "turn", 0, .1, role="integrator", writable=False) +
                  span(2, "module", 1, 5, ok=False, module="m", wave=1) +
                  span(3, "prepare", 1, 2, module="m", wave=1) +
                  span(4, "turn", 2, 4, ok=False, role="worker", module="m", prompt_bytes=16) +
                  span(5, "test", 4, 5, ok=False, scope="module", module="m", group=1) +
                  span(6, "stage", 5, 9, stage="review") +
                  span(7, "turn", 5, 9, role="reviewer") +
                  span(8, "turn", 10, 12, role="repair") +
                  span(9, "turn", 13, 13.2, role="reviewer", resume=True))
        events[0].update(prompt="secret", argv=["secret"], thread_id="secret")
        metrics, timeline = analyze(sorted(events, key=lambda item: item["t"]), 8)
        self.assertEqual(metrics["role_s"], dict(integrator=.1, worker=2, reviewer=4.2, repair=2))
        self.assertEqual(metrics["worker_s"], {"m": 2})
        self.assertEqual(metrics["worker_window_s"], 2)
        self.assertNotIn("secret", json.dumps(timeline))
        spans = timeline["spans"]
        self.assertEqual([s["kind"] for s in spans[1:4]], ["module", "prepare", "turn"])
        self.assertEqual(spans[3], dict(kind="turn", start_s=2, end_s=4, ok=False,
                                        role="worker", module="m", prompt_bytes=16))
        self.assertEqual(spans[4]["scope"], "module")
        self.assertTrue(spans[-1]["resume"])

    def test_recovery_gap_is_idle_and_interrupted_turn_is_not_invented(self):
        events = [event(0, "run", recovery=False),
                  *span(1, "turn", 1, 3, ok=False, role="developer"),
                  event(4, "turn_start", span=2, role="worker", module="orphan"),
                  event(20, "run", recovery=True),
                  event(21, "turn_end", span=2, ok=False),
                  *span(3, "turn", 22, 23, role="developer", resume=True),
                  event(24, "stop", ok=True, reason="complete")]
        metrics, timeline = analyze(iter(events), 1)
        self.assertEqual(metrics["worker_s"], {"developer": 3})
        self.assertEqual(metrics["role_s"], {"developer": 3})
        self.assertEqual(metrics["histogram_s"], {"0": 19, "1": 3})
        self.assertEqual(len(timeline["spans"]), 2)
        self.assertEqual(metrics["utilization"], round(3 / 22, 6))

    def test_capacity_waits_are_wall_time_queue_is_per_module(self):
        def capacity(t, reason, active, queued, **fields):
            return event(t, "capacity", reason=reason, active=active, queued=queued, **fields)

        events = [
            *(event(0, "ready", module=name) for name in "abcd"),
            capacity(0, "available", 0, 4, cpu_percent=0, free_mib=900),
            event(0, "dispatch", module="a", weight=2),
            capacity(1, "pool", 1, 3), capacity(2, "pool", 1, 3),
            capacity(3, "memory", 1, 3, free_mib=100),
            capacity(5, "available", 1, 3), event(5, "dispatch", module="b"),
            capacity(5, "weight", 2, 2), event(6, "module_end", module="a", span=1, ok=True),
            capacity(6, "available", 1, 2), event(6, "dispatch", module="c"),
            capacity(6, "cpu", 2, 1, cpu_percent=95.5),
            event(8, "stop", ok=False, reason="error"), event(100, "run", recovery=True),
            event(100, "ready", module="d"), capacity(101, "available", 0, 1),
            event(101, "dispatch", module="d"), event(102, "stop", ok=True, reason="complete"),
        ]
        metrics, timeline = analyze(events, 4)
        self.assertEqual(metrics["peak_workers"], 0)
        self.assertEqual(timeline["scheduling"], dict(
            wait_s=dict(pool=2, memory=2, weight=1, cpu=2), queue_s=dict(a=0, b=5, c=6, d=1),
            peak_slots=2, cpu_peak_percent=95.5, min_free_mib=100))

    def test_no_payload_no_samples_no_unbounded_wait(self):
        events = [event(0, "run"), event(1, "capacity"), event(2, "dispatch"),
                  *span(1, "turn", 2, 3),
                  event(4, "capacity", reason="cpu", queued=0, active=0),
                  event(5, "capacity", reason="budget", queued=1, active=0)]
        metrics, timeline = analyze(events, 1)
        self.assertEqual(metrics["role_s"], {})
        self.assertEqual(timeline["scheduling"], dict(
            wait_s={}, queue_s={}, peak_slots=0, cpu_peak_percent=None, min_free_mib=None))
