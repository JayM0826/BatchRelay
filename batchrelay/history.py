"""Per-project metrics snapshots. Writers already hold state.lock(root).

Readers need no coordinator lock. Each SQLite file is immutable once published.
Reports are individually atomic derivatives. The database replacement comes last
so a failed rebuild never destroys the previous authoritative history.
"""
from contextlib import closing, ExitStack
import json
import os
from pathlib import Path
import sqlite3
import stat
import time

from .context import _directory, _linked
from .state import staged


def _regular(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if _linked(info) or not stat.S_ISREG(info.st_mode):
        raise RuntimeError("Unsafe metrics file")
    return True


def _batch(summary):
    n = summary.get("batch") if type(summary) is dict else None
    if type(n) is not int or not 0 < n < 2**63:
        raise ValueError("Invalid metrics batch")
    return n


def _json(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _read(folder, limit):
    path = folder / "history.sqlite"
    try:
        _directory(folder, False)
    except FileNotFoundError:
        return []
    if not _regular(path):
        return []
    uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            query = "SELECT batch, summary FROM batches ORDER BY batch DESC LIMIT ?"
            records = []
            for batch, payload in db.execute(query, (limit,)):
                summary = json.loads(payload)
                if _batch(summary) != batch:
                    raise ValueError
                records.append(summary)
            return records[::-1]
    except (sqlite3.Error, ValueError, TypeError, RecursionError):
        raise RuntimeError("Invalid metrics history. Rebuild from local records.") from None


def rows(root: Path, limit: int = 30) -> list[dict]:
    """Return the last N batches in ascending order without creating files."""
    if type(limit) is not int or not 0 < limit < 2**63:
        raise ValueError("Expected a positive history limit")
    return _read(root / "metrics", limit)


def _replace(src, dst):
    # Windows readers may briefly hold the destination open.
    for attempt in range(6):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 5:
                raise
            time.sleep(.01 * 2**attempt)


def _commit(documents, folder=None, records=None):
    with ExitStack() as stack:
        if records is not None:
            from .reports import render_history

            documents[folder / "history.html"] = render_history(records).encode("utf-8")
            path = folder / "history.sqlite"
            _directory(folder, True)
            _regular(path)
            snapshot = stack.enter_context(staged(folder, b""))
            with closing(sqlite3.connect(snapshot)) as db, db:
                db.execute("CREATE TABLE batches "
                           "(batch INTEGER PRIMARY KEY, summary TEXT NOT NULL)")
                db.executemany("INSERT INTO batches VALUES (?, ?)",
                               ((r["batch"], _json(r)) for r in records))

        # Prepare all writes and rollback copies before exposing any new file.
        pending = []
        for dst, data in documents.items():
            _directory(dst.parent, True)
            old = None
            if _regular(dst):
                old = stack.enter_context(staged(dst.parent, dst.read_bytes()))
            tmp = stack.enter_context(staged(dst.parent, data))
            pending.append((dst, tmp, old))
        with ExitStack() as rollback:
            for dst, tmp, old in pending:
                _replace(tmp, dst)
                if old is None:
                    rollback.callback(dst.unlink, missing_ok=True)
                else:
                    rollback.callback(_replace, old, dst)
            if records is not None:
                _replace(snapshot, path)
            rollback.pop_all()


def _ordered(summaries):
    by_batch = {_batch(s): s for s in summaries}
    return [by_batch[n] for n in sorted(by_batch)]


def rebuild(root: Path, summaries: list[dict]) -> None:
    """Replace the index from trusted summaries, even if the old database is corrupt."""
    _commit({}, root / "metrics", _ordered(summaries))


def _documents(root, summary, timeline, records):
    from .reports import render

    batch = root / "metrics" / f"batch-{_batch(summary):03d}"
    return {
        batch / "metrics.json": _json(summary).encode("utf-8"),
        batch / "timeline.json": _json(timeline).encode("utf-8"),
        batch / "report.html": render(summary, timeline, records).encode("utf-8"),
    }


def write_batch(root: Path, summary: dict, timeline: dict, rows: list[dict]) -> None:
    """Regenerate one batch from a known history without changing the index."""
    _commit(_documents(root, summary, timeline, rows))


def rebuild_reports(root: Path, snapshots: list[tuple[dict, dict]]) -> None:
    """Stage the entire rebuild, including snapshots, before replacing any index."""
    records = _ordered([summary for summary, _ in snapshots])
    documents = {}
    for summary, timeline in snapshots:
        documents.update(_documents(root, summary, timeline, records))
    _commit(documents, root / "metrics", records)


def publish(root: Path, summary: dict, timeline: dict) -> None:
    """Publish sanitized aggregate data. Repeated batches replace their prior row."""
    folder = root / "metrics"
    records = _ordered([*_read(folder, -1), summary])
    _commit(_documents(root, summary, timeline, records), folder, records)
