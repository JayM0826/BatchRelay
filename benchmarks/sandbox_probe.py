"""Exercise simultaneous native test requests in a disposable checkout.

This command never calls a model or runs repository-supplied tests. The
default workload is also compatible with the BatchRelay v0.4 run_test API.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import time

from batchrelay import __version__
from batchrelay.checks import run_test
from batchrelay.codex import resolve_codex


_PROBE = """
import errno
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from uuid import uuid4

scratch = Path(os.environ["TEMP"]).resolve(strict=True)
assert scratch == Path(os.environ["TMP"]).resolve(strict=True)
assert scratch == Path(os.environ["TMPDIR"]).resolve(strict=True)
assert not scratch.is_relative_to(Path.cwd().resolve())

def denied(folder):
    try:
        with (folder / uuid4().hex).open("xb"):
            pass
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            return
        raise
    raise RuntimeError("Unexpected filesystem grant")

denied(Path.cwd())
if sys.argv[1] == "read-only":
    denied(scratch)
else:
    assert scratch == Path(tempfile.gettempdir()).resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp:
        assert Path(tmp).resolve().parent == scratch
        db = Path(tmp) / "test.db"
        con = sqlite3.connect(db)
        try:
            con.execute("CREATE TABLE probe(id INTEGER)")
            con.execute("INSERT INTO probe VALUES(1)")
            con.commit()
            assert con.execute("SELECT id FROM probe").fetchone() == (1,)
        finally:
            con.close()
"""


def measure(exe, workers, rounds, read_only=False):
    access = "read-only" if read_only else "private-temp"
    opts = {"read_only": True} if read_only else {}
    command = ["python", "-I", "-B", "-c", _PROBE, access]
    samples = []
    with TemporaryDirectory(prefix="batchrelay-probe-") as folder:
        root = Path(folder).resolve()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for _ in range(rounds):
                start = Barrier(workers, timeout=30)

                def probe(index):
                    start.wait()
                    try:
                        run_test(exe, root, command, lambda: None, 60, **opts)
                    except (RuntimeError, OSError):
                        return False
                    return True

                t0 = time.monotonic()
                passed = sum(pool.map(probe, range(workers)))
                samples.append(dict(passed=passed, failed=workers - passed,
                                    elapsed_s=round(time.monotonic() - t0, 3)))
                if any(root.iterdir()):
                    raise RuntimeError("Probe checkout was modified")
    return dict(version=__version__, access=access, requested_workers=workers,
                rounds=samples, passed=sum(r["passed"] for r in samples),
                failed=sum(r["failed"] for r in samples))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--workers", type=int, default=6, choices=range(1, 9))
    parser.add_argument("--rounds", type=int, default=3, choices=range(1, 21))
    parser.add_argument("--read-only", action="store_true", help="Verify read-only profiles (v0.5+)")
    args = parser.parse_args(argv)
    result = measure(resolve_codex(), args.workers, args.rounds, args.read_only)
    print(json.dumps(result))
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
