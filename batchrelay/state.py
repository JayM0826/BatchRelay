"""User-local journal. One coordinator, multiple worker threads."""
import contextlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path


# The process lock excludes other coordinators. This lock also covers the
# cross-batch session uniqueness check and separate handles to the same batch.
_journal_lock = threading.RLock()


def home():
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "state")) / "BatchRelay"


@contextlib.contextmanager
def lock(root):
    root.mkdir(exist_ok=True, parents=True, mode=0o700)
    with (root / "owner.lock").open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("Another coordinator owns this repository") from None
        yield


@contextlib.contextmanager
def staged(folder, content):
    """Flush a private temporary file on the destination volume before publication."""
    tmp = tempfile.NamedTemporaryFile(dir=folder, suffix=".pending", delete=False)
    try:
        with tmp:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        yield Path(tmp.name)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def save(path, data):
    raw = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
    with staged(path.parent, raw) as tmp:
        # A concurrent status reader may briefly prevent Windows renames.
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(.01 * 2**attempt)


class Journal:
    def __init__(self, root, number):
        self.root, self.n = root, number
        self.dir = root / str(number)
        self.file = self.dir / "state.json"
        with _journal_lock:
            self.data = self._load() if self.file.exists() else {}

    def _load(self):
        return json.loads(self.file.read_text("utf-8"))

    def _record(self, data):
        save(self.file, data)
        # Existing callers hold a reference to this dictionary. Publish only
        # after the durable write succeeds, without clearing the live view.
        self.data.update(data)

    def claim(self, **fields):
        try:
            self.dir.mkdir(mode=0o700)
        except FileExistsError:
            raise RuntimeError("Duplicate claim or interrupted batch. Inspect status") from None
        with _journal_lock:
            now = time.time()
            self._record(dict(batch=self.n, started=now, phase="claimed",
                              history=[["claimed", now]], sessions={}, **fields))
            print(f"#{self.n} claimed", flush=True)

    def _change(self, fields, phase=None):
        if fields.keys() & {"phase", "history", "batch", "sessions"}:
            raise RuntimeError("Protected journal fields")
        with _journal_lock:
            data = self._load() | fields
            if phase is not None:
                data["phase"] = phase
                data["history"].append([phase, time.time()])
            self._record(data)
            if phase is not None:
                print(f"#{self.n} {phase}", flush=True)

    def mark(self, phase, **fields):
        self._change(fields, phase)

    def update(self, **fields):
        self._change(fields)

    def check(self):
        with _journal_lock:
            if (self.root / "STOP").exists():
                raise RuntimeError("Stopped by operator")
            if self.data and time.time() >= self.data["deadline"]:
                raise RuntimeError("Batch deadline exceeded")

    def bind(self, role, session):
        with _journal_lock:
            data = self._load()
            roles = data["sessions"]
            if role in roles:
                if roles[role] != session:
                    raise RuntimeError("Unexpected session on resume")
                self.data.update(data)
                return
            for path in self.root.glob("*/state.json"):
                if session in json.loads(path.read_text("utf-8"))["sessions"].values():
                    raise RuntimeError("Session was already assigned")
            roles[role] = session
            self._record(data)

    def summary(self):
        with _journal_lock:
            return {k: self.data[k] for k in (
                "batch", "phase", "base", "head", "issue", "pr", "merged", "deadline", "halt",
                "pool_limit", "peak_workers", "peak_slots", "turns", "wave",
                "recovery_attempts", "auto_recoveries"
            ) if k in self.data}
