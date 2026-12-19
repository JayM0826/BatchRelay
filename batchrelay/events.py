"""Private, best-effort telemetry. One coordinator, many concurrent writers."""

from contextlib import contextmanager, suppress
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import threading
import time

from .context import _directory, _linked
from .graph import _DEVICE, _ID


_SPANS = {
    "turn": "role module writable resume prompt_bytes",
    "test": "scope module group attempt",
    "module": "module wave",
    "prepare": "module wave",
    "integrate": "module wave",
    "stage": "stage",
}
_EVENTS = {
    "run": "recovery version codex_version mode",
    "stop": "ok reason",
    "review": "verdict",
    "usage": "role module input_tokens cached_input_tokens output_tokens reasoning_output_tokens",
    "ready": "module wave weight",
    "dispatch": "module wave weight",
    "capacity": "wave active queued capacity reason cpu_percent free_mib",
    "ci": "event run_id attempt result queue_s execution_s",
    "reconcile": "changed",
}
_REQUIRED = {
    "turn": {"role"}, "usage": {"role"}, "stage": {"stage"}, "review": {"verdict"},
    "module": {"module"}, "ready": {"module"}, "dispatch": {"module"},
    "prepare": {"module"}, "integrate": {"module"}, "capacity": {"active", "queued", "reason"},
    "ci": {"event", "run_id", "attempt", "result"}, "reconcile": {"changed"},
}
_ENUMS = {
    "role": "worker reviewer integrator repair developer",
    "mode": "live production scripted",
    "scope": "module candidate early ci_check",
    "stage": "intake publish pr_wait merge main_wait handover repair draft_retry test_suite review reconcile",
    "event": "push pull_request",
    "result": "pending success failed",
    "verdict": "approve reject",
    "stop": "complete error timeout cancelled stopped interrupted",
    "capacity": "available pool cpu memory budget probe weight dependencies",
}
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?")
_PRIVATE = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}|gh[pousr]_|github_pat_|(?:^|[-_])sk-")


def _count(value):
    return type(value) is int and 0 <= value < 2**63


def _number(value):
    return type(value) in (int, float) and 0 <= value < 2**63 and math.isfinite(value)


def _valid(kind, fields, span):
    schema = _SPANS if span else _EVENTS
    if (type(kind) is not str or kind not in schema or
            not _REQUIRED.get(kind, set()) <= fields.keys() <= set(schema[kind].split())):
        return False
    for key, value in fields.items():
        if key == "module":
            valid = (type(value) is str and _ID.fullmatch(value) and not _DEVICE.fullmatch(value)
                     and not _PRIVATE.search(value))
        elif key in ("version", "codex_version"):
            valid = type(value) is str and len(value) <= 40 and _VERSION.fullmatch(value)
        elif key in ("writable", "resume", "recovery", "ok"):
            valid = type(value) is bool
        elif key == "cpu_percent":
            valid = _number(value) and value <= 100
        elif key in ("queue_s", "execution_s"):
            valid = value is None or _number(value)
        elif kind == "ci" and key in ("run_id", "attempt"):
            valid = _count(value) and value > 0
        elif key in ("role", "mode", "scope", "stage", "verdict", "reason", "event", "result"):
            options = _ENUMS[kind if key == "reason" else key]
            valid = type(value) is str and value in options.split()
        else:
            valid = _count(value)
        if not valid:
            return False
    return True


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _parse(line, seq, t, opened, seen):
    row = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
    if (type(row) is not dict or not _count(row.get("seq")) or not _number(row.get("t"))
            or row["seq"] <= seq or row["t"] < t):
        raise ValueError
    fields = row.copy()
    del fields["seq"], fields["t"]
    kind = fields.pop("kind", None)
    if _valid(kind, fields, False):
        return row
    if type(kind) is not str:
        raise ValueError
    base, _, phase = kind.rpartition("_")
    span = fields.pop("span", None)
    if not _count(span) or not span:
        raise ValueError
    if phase == "end" and type(fields.pop("ok", None)) is not bool:
        raise ValueError
    if not _valid(base, fields, True):
        raise ValueError
    if phase == "start" and span not in seen:
        seen.add(span)
        opened[span] = (base, fields)
    elif phase == "end" and opened.get(span) == (base, fields):
        del opened[span]
    else:
        raise ValueError
    return row


def _regular(path):
    info = path.lstat()
    if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError
    return info


def _append(path, original, data):
    flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not os.path.samestat(original, info) or info.st_nlink != 1:
            raise OSError
        if os.write(fd, data) != len(data):
            raise OSError
    finally:
        os.close(fd)


def read_events(folder: Path) -> tuple[list[dict], bool]:
    """Only return validated rows. A crash or corrupt line makes coverage partial."""
    rows, opened, seen = [], {}, set()
    complete = True
    try:
        _directory(folder.absolute(), False)
        path = folder / "events.jsonl"
        info = _regular(path)
        with path.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                return [], False
            while line := stream.readline(4097):
                try:
                    if len(line) > 4096:
                        while line and not line.endswith(b"\n"):
                            line = stream.readline(4097)
                        raise ValueError
                    if not line.endswith(b"\n"):
                        complete = False
                    seq = rows[-1]["seq"] if rows else 0
                    t = rows[-1]["t"] if rows else 0
                    row = _parse(line, seq, t, opened, seen)
                    if row["kind"] in ("run", "stop") and opened:
                        complete = False
                        opened.clear()
                    complete &= row["seq"] == seq + 1
                    rows.append(row)
                except (ValueError, OverflowError, RecursionError):
                    complete = False
    except (OSError, RuntimeError, ValueError):
        return rows, False
    return rows, bool(rows) and complete and not opened


class Recorder:
    def __init__(self, folder: Path, *, recover: bool = False):
        self._lock = threading.Lock()
        self.complete = True
        self._info = None
        self._seq = self._span = 0
        self._elapsed = 0.0
        try:
            _directory(folder.absolute(), True)
            self._path = folder / "events.jsonl"
            if recover and os.path.lexists(self._path):
                info = _regular(self._path)
                rows, complete = read_events(folder)
                if rows:
                    self._seq = rows[-1]["seq"]
                    self._span = max(row.get("span", 0) for row in rows)
                    gap = max(0, time.time_ns() - info.st_mtime_ns) / 1e9
                    self._elapsed = rows[-1]["t"] + gap
                if not complete:
                    self._warn()
                    # Keep all prior bytes. Never concatenate a new event to a torn line.
                    if info.st_size:
                        with self._path.open("rb") as stream:
                            stream.seek(-1, os.SEEK_END)
                            if stream.read(1) != b"\n":
                                _append(self._path, info, b"\n")
                    self._seq += 1
            else:
                os.close(os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                info = _regular(self._path)
                if recover:
                    self._seq = 1  # Earlier evidence is missing; retain a detectable gap.
                    self._warn()
            self._start = time.perf_counter()
            self._info = info
        except Exception:
            self._warn()

    def _warn(self):
        if self.complete:
            self.complete = False
            with suppress(Exception):
                print("BatchRelay metrics incomplete.", file=sys.stderr)

    def _record(self, kind, fields, phase="", span=None, ok=None):
        with self._lock:
            if self._info is None:
                return
            try:
                self._seq += 1
                if not _valid(kind, fields, bool(phase)):
                    self._warn()
                    return
                t = self._elapsed + (time.perf_counter() - self._start)
                row = dict(seq=self._seq, t=t, kind=kind + phase, **fields)
                if phase == "_start":
                    self._span += 1
                    span = self._span
                if phase:
                    row["span"] = span
                if phase == "_end":
                    row["ok"] = ok
                data = (json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n").encode()
                _append(self._path, self._info, data)
                return span
            except Exception:
                self._info = None
                self._warn()

    def emit(self, kind, **fields):
        self._record(kind, fields)

    @contextmanager
    def span(self, kind, **fields):
        span = self._record(kind, fields, "_start")
        ok = False
        try:
            yield
            ok = True
        finally:
            if span is not None:
                self._record(kind, fields, "_end", span, ok)
