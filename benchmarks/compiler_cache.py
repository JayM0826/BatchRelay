"""Measure actual Cargo work across two independent local clones of one trusted commit."""
import json
import os
from pathlib import Path
import shutil
import tempfile

from batchrelay import buildcache


def compare(repo, **options):
    """Cloning is outside measured build windows. No GitHub or Codex calls."""
    repo = buildcache._checkout(repo)
    git = shutil.which("git")
    if not git:
        raise RuntimeError("Expected a local Git installation")
    # Native Windows linkers can exceed MAX_PATH under a descriptive temp
    # prefix once Cargo appends its generated source and artifact paths.
    windows = os.name == "nt"
    with tempfile.TemporaryDirectory(prefix="b" if windows else "relay-compiler-",
                                     dir=os.getenv("LOCALAPPDATA") if windows else None) as tmp:
        parent = Path(tmp).resolve()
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
