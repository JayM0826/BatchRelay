"""Exercise Codex usage telemetry offline, including concurrent JSONL readers."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from batchrelay.codex import Codex, _Turn, capture_usage


def events(tid, usage):
    return [
        {"type": "thread.started", "thread_id": tid},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {
            "type": "agent_message", "phase": "final_answer", "text": "private",
            "usage": {"input_tokens": 999},
        }},
        {"type": "turn.completed", "usage": usage},
    ]


def parse(stream, code=0):
    turn = _Turn(None, lambda _: None)
    for event in stream:
        turn.event(json.dumps(event).encode())
    turn.finish(code)
    return turn


class UsageTests(unittest.TestCase):
    def test_only_actual_counters_after_verified_turn_once(self):
        tid = str(uuid4())
        actual = dict(input_tokens=80, cached_input_tokens=45, output_tokens=12,
                      reasoning_output_tokens=0)
        recorded = []
        with capture_usage(recorded.append):
            turn = parse(events(tid, {**actual, "cache_write_input_tokens": 7,
                                      "session": tid, "message": "private"}))
            self.assertEqual(turn.finish(0), (tid, "private"))
            parse(events(tid, {"input_tokens": 33, "output_tokens": 8}))
        self.assertEqual(recorded, [actual, {"input_tokens": 33, "output_tokens": 8}])

    def test_missing_or_invalid_counters_are_not_estimated(self):
        recorded = []
        tid = str(uuid4())
        with capture_usage(recorded.append):
            absent = events(tid, None)
            del absent[-1]["usage"]
            parse(absent)
            for invalid in (None, False, 1, [], "private", {}, {"unknown": 3},
                            {"input_tokens": True, "cached_input_tokens": -1,
                             "output_tokens": 4.2, "reasoning_output_tokens": "5"}):
                parse(events(tid, invalid))
            parse(events(tid, {"input_tokens": 0, "cached_input_tokens": None}))
        self.assertEqual(recorded, [{"input_tokens": 0}])

    def test_validation_still_rejects_failed_or_extra_events_before_reporting(self):
        recorded = []
        stream = events(str(uuid4()), {"input_tokens": 5})
        with capture_usage(recorded.append):
            for rows, code in ((stream, 1), (stream[:-1], 0), (stream + stream[-1:], 0)):
                with self.assertRaises(RuntimeError):
                    parse(rows, code)
        self.assertEqual(recorded, [])

    def test_nested_capture_restores_context_after_exception(self):
        def broken(_):
            raise ValueError("private")

        outer, inner = [], []
        stream = events(str(uuid4()), {"output_tokens": 7})
        with capture_usage(outer.append):
            with self.assertRaises(InterruptedError), capture_usage(inner.append):
                parse(stream)
                raise InterruptedError
            with capture_usage(broken):
                parse(stream)
            parse(stream)
        parse(stream)
        self.assertEqual(inner, [{"output_tokens": 7}])
        self.assertEqual(outer, inner)

    def test_parallel_turns_emit_on_correct_caller_thread(self):
        gate = threading.Barrier(2, timeout=20)
        client = Codex(sys.executable)

        def command(cwd, writable, tid, scratch):
            rows = events(tid, {"input_tokens": int(cwd.name)})
            lines = "".join(json.dumps(event) + "\n" for event in rows)
            return [sys.executable, "-I", "-c",
                    f"import sys; sys.stdin.read(); print({lines!r},end='')"]

        def worker(number):
            cwd = Path(tmp) / str(number)
            cwd.mkdir()
            tid = str(uuid4())
            recorded = []
            with capture_usage(lambda d: recorded.append((threading.get_ident(), d))):
                gate.wait()
                result = client.run(cwd, "private", False, tid, lambda _: None, lambda: None, 30)
            self.assertEqual(result, (tid, "private"))
            self.assertEqual(recorded, [(threading.get_ident(), {"input_tokens": number})])

        with tempfile.TemporaryDirectory() as tmp, patch.object(client, "_command", command):
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(worker, (11, 22)))
