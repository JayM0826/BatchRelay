"""User-local, single-writer journal. No repository data is executable policy."""
import contextlib
import json
import os
import time
from pathlib import Path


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


def save(path, data):
    tmp = path.with_suffix(".pending")
    with tmp.open("w", encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False, indent=2)
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, path)


class Journal:
    def __init__(self, root, number):
        self.root, self.n = root, number
        self.dir = root / str(number)
        self.file = self.dir / "state.json"
        self.data = json.loads(self.file.read_text("utf-8")) if self.file.exists() else {}

    def claim(self, **fields):
        try:
            self.dir.mkdir(mode=0o700)
        except FileExistsError:
            raise RuntimeError("Duplicate claim or interrupted batch. Inspect status") from None
        self.mark("claimed", batch=self.n, started=time.time(), history=[], sessions={}, **fields)

    def mark(self, phase, **fields):
        self.data.update(fields, phase=phase)
        self.data["history"].append([phase, time.time()])
        save(self.file, self.data)
        print(f"#{self.n} {phase}", flush=True)

    def check(self):
        if (self.root / "STOP").exists():
            raise RuntimeError("Stopped by operator")
        if self.data and time.time() >= self.data["deadline"]:
            raise RuntimeError("Batch deadline exceeded")

    def bind(self, role, session):
        roles = self.data["sessions"]
        if role in roles:
            if roles[role] != session:
                raise RuntimeError("Unexpected session on resume")
            return
        for path in self.root.glob("*/state.json"):
            if session in json.loads(path.read_text("utf-8"))["sessions"].values():
                raise RuntimeError("Session was already assigned")
        roles[role] = session
        save(self.file, self.data)

    def summary(self):
        return {k: self.data[k] for k in (
            "batch", "phase", "base", "head", "issue", "pr", "merged", "deadline", "halt"
        ) if k in self.data}
