"""Measure actual Cargo work across two independent local clones of one trusted commit."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import tempfile
import time

from batchrelay import buildcache


def _cleanup(folder, windows):
    # Windows can temporarily hold a newly linked executable open. CPython can
    # report this as NotADirectoryError while trying to unlink the locked file.
    for delay in (0, .25, .5, 1, 2, 4, 8):
        if delay:
            time.sleep(delay)
        try:
            folder.cleanup()
            return
        except OSError as exc:
            if not windows or getattr(exc, "winerror", None) not in (5, 32, 33, 267):
                raise
    raise RuntimeError("Compiler benchmark scratch files still in use")


@contextmanager
def _workspace():
    # Use a short private path for the Windows linker and Cargo artifacts.
    windows = os.name == "nt"
    folder = tempfile.TemporaryDirectory(prefix="b" if windows else "relay-compiler-",
                                         dir=os.getenv("LOCALAPPDATA") if windows else None)
    try:
        yield Path(folder.name).resolve()
    finally:
        _cleanup(folder, windows)


def compare(repo, **options):
    """Cloning is outside measured build windows. No GitHub or Codex calls."""
    repo = buildcache._checkout(repo)
    git = shutil.which("git")
    if not git:
        raise RuntimeError("Expected a local Git installation")
    with _workspace() as parent:
        roots = [parent / name for name in ("one", "two")]
        for root in roots:
            buildcache._run([git, "clone", "--local", "--no-hardlinks",
                             "--quiet", "--no-checkout", "--no-tags", "--", str(repo), str(root)],
                            parent, buildcache._environment() | {"GIT_ALLOW_PROTOCOL": "file"}, None)
        cold, warm = [buildcache.build(r, parent / "c", **options) for r in roots]
        if (cold["fresh"] or cold["key"] != warm["key"] or not warm["fresh"] or
                cold["local_rebuilt"] != warm["local_rebuilt"]):
            raise RuntimeError("Need a stable offline workspace with compiled registry dependencies")
        return dict(cold=cold, warm=warm,
                    saved_s=round(cold["elapsed_s"] - warm["elapsed_s"], 3))


if __name__ == "__main__":
    args = buildcache.parser(benchmark=True).parse_args()
    try:
        print(json.dumps(compare(**vars(args)), indent=2))
    except (OSError, RuntimeError, ValueError, KeyError):
        raise SystemExit("Trusted two-clone comparison failed; verify offline prerequisites") from None
