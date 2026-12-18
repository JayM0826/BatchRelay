"""Offline telemetry tests with a real journal and concurrent worker turns."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from batchrelay.events import Recorder, read_events


class TestEvents(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "metrics"
        self.path = self.folder / "events.jsonl"
        self.warning = self.enterContext(redirect_stderr(io.StringIO()))

    def test_concurrent_workers_have_unique_paired_spans(self):
        r = Recorder(self.folder)
        r.emit("run", recovery=False, version="0.3.0", codex_version="1.0.0-rc.1", mode="live")
        barrier = threading.Barrier(8, timeout=10)

        def worker(index):
            module = f"worker-{index}"
            r.emit("ready", module=module, weight=1, wave=1)
            r.emit("dispatch", module=module, weight=1, wave=1)
            with r.span("module", wave=1, module=module):
                with r.span("prepare", module=module, wave=1):
                    pass
                with r.span("turn", role="worker", module=module, prompt_bytes=10,
                            writable=True, resume=False):
                    barrier.wait()
                    r.emit("usage", role="worker", module=module, input_tokens=30,
                           cached_input_tokens=2, output_tokens=4, reasoning_output_tokens=0)
                with r.span("test", scope="module", module=module, group=1):
                    pass

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(worker, range(8)))
        r.emit("capacity", wave=1, queued=0, active=0, capacity=8, reason="available",
               cpu_percent=10.5, free_mib=4000)
        with r.span("integrate", module="worker-0", wave=1):
            pass
        with r.span("stage", stage="review"):
            r.emit("review", verdict="approve")
        r.emit("stop", ok=True, reason="complete")
        rows, complete = read_events(self.folder)
        self.assertTrue(r.complete and complete)
        self.assertEqual(self.warning.getvalue(), "")
        self.assertEqual([e["seq"] for e in rows], list(range(1, len(rows) + 1)))
        self.assertEqual([e["t"] for e in rows], sorted(e["t"] for e in rows))
        starts = {e["span"] for e in rows if e["kind"].endswith("_start")}
        ends = {e["span"] for e in rows if e["kind"].endswith("_end") and e["ok"]}
        self.assertEqual(starts, ends)
        self.assertEqual(len(starts), 34)
        self.assertEqual(sum(e["kind"] == "usage" for e in rows), 8)

    def test_failed_turn_does_not_expose_exception_or_change_control_flow(self):
        r = Recorder(self.folder)
        with self.assertRaises(KeyboardInterrupt), r.span("turn", role="developer"):
            raise KeyboardInterrupt("private text")
        rows, complete = read_events(self.folder)
        self.assertTrue(complete)
        self.assertFalse(rows[-1]["ok"])
        self.assertNotIn("private", self.path.read_text("utf-8"))

    def test_restart_retains_sequence_spans_and_wall_gap(self):
        with patch("batchrelay.events.time.perf_counter", side_effect=[100, 102, 104]):
            r = Recorder(self.folder)
            with r.span("stage", stage="intake"):
                pass
        old = self.path.read_bytes()
        resumed_ns = self.path.stat().st_mtime_ns + 30_000_000_000
        with patch("batchrelay.events.time.time_ns", return_value=resumed_ns), \
                patch("batchrelay.events.time.perf_counter", side_effect=[3, 4, 5, 6]):
            recovered = Recorder(self.folder, recover=True)
            recovered.emit("run", recovery=True)
            with recovered.span("stage", stage="handover"):
                pass
        rows, complete = read_events(self.folder)
        self.assertTrue(complete and recovered.complete)
        self.assertTrue(self.path.read_bytes().startswith(old))
        self.assertEqual([e["t"] for e in rows], [2, 4, 35, 36, 37])
        self.assertNotEqual(rows[0]["span"], rows[-1]["span"])

    def test_torn_tail_isolated_and_partial_after_restart(self):
        Recorder(self.folder).emit("run", recovery=False)
        with self.path.open("ab") as stream:
            stream.write(b'{"seq":2,"t":3,"kind":"usage","private":')
        old = self.path.read_bytes()
        r = Recorder(self.folder, recover=True)
        r.emit("run", recovery=True)
        r.emit("stop", ok=True, reason="complete")
        rows, complete = read_events(self.folder)
        self.assertFalse(complete)
        self.assertFalse(r.complete)
        self.assertTrue(self.path.read_bytes().startswith(old))
        self.assertEqual([e["kind"] for e in rows], ["run", "run", "stop"])

    def test_untrusted_fields_are_never_written_or_warned_verbatim(self):
        r = Recorder(self.folder)
        for kind, fields in [
            ("unknown", {}), ("run", {"argv": "private"}), ("run", {"version": "private"}),
            ("run", {"codex_version": "1.0.0-" + "x" * 40}),
            ("run", {"recovery": 1}), ("review", {"verdict": "private"}),
            ("usage", {"role": "worker", "output_tokens": True}),
            ("usage", {"role": "worker", "input_tokens": -1}),
            ("ready", {"module": "../private"}),
            ("dispatch", {"module": "00000000-1111-2222-3333-444444444444"}),
            ("capacity", {"active": 1, "queued": 1, "reason": "cpu", "cpu_percent": float("nan")}),
            ("stop", {"reason": "pool"}), ("run", {"seq": 1}),
        ]:
            r.emit(kind, **fields)
        with r.span("turn", role="worker", prompt="private"):
            pass
        r.emit("stop", reason="error", ok=False)
        rows, complete = read_events(self.folder)
        self.assertFalse(complete or r.complete)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("private", self.warning.getvalue() + self.path.read_text("utf-8"))
        self.assertEqual(len(self.warning.getvalue().splitlines()), 1)

    def test_invalid_essential_fields_and_corrupt_data_do_not_reach_analysis(self):
        self.folder.mkdir()
        payloads = [
            {"kind": "turn_start", "span": 1}, {"kind": "module_start", "span": 2},
            {"kind": "ready"}, {"kind": "dispatch"}, {"kind": "capacity", "reason": "budget"},
            {"kind": "review"}, {"kind": "usage"}, {"kind": "stage_start", "span": 3},
            {"kind": "run", "t": float("inf")}, {"kind": "run", "seq": False},
            {"kind": "run", "hidden": "private"}, {"kind": []},
        ]
        raw = b"".join((json.dumps({"seq": n, "t": n} | row) + "\n").encode()
                       for n, row in enumerate(payloads, 1))
        self.path.write_bytes(raw + b'\xff\n{"seq":50,"seq":51,"kind":"run","t":50}\n'
                              + b"x" * 5000 + b'{"seq":52,"kind":"run","t":52}\n')
        self.assertEqual(read_events(self.folder), ([], False))

    def test_out_of_order_gaps_and_unmatched_spans_are_partial(self):
        self.folder.mkdir()
        begin = dict(seq=1, t=1, kind="stage_start", span=1, stage="merge")
        end = dict(seq=2, t=2, kind="stage_end", span=1, stage="merge", ok=True)
        for tail in ([], [end | {"stage": "intake"}], [end | {"seq": 4}], [end | {"ok": 1}],
                     [end | {"seq": 1}], [end | {"t": 0}], [end | {"span": 2}],
                     [dict(seq=2, t=2, kind="run"), end | {"seq": 3}]):
            with self.subTest(tail=tail):
                self.path.write_text("".join(json.dumps(e) + "\n" for e in [begin, *tail]))
                self.assertFalse(read_events(self.folder)[1])

    def test_io_failure_warns_once_without_masking_delivery_or_errors(self):
        r = Recorder(self.folder)
        with patch("batchrelay.events.os.write", side_effect=OSError("private path")):
            with r.span("stage", stage="intake"):
                r.emit("run")
            with self.assertRaisesRegex(ValueError, "application"), r.span("test"):
                raise ValueError("application")
        self.assertFalse(r.complete)
        self.assertEqual(len(self.warning.getvalue().splitlines()), 1)
        self.assertNotIn("private", self.warning.getvalue())
        blocked = Recorder(self.path)
        blocked.emit("run")
        self.assertFalse(blocked.complete)
        self.assertEqual(read_events(self.path), ([], False))
