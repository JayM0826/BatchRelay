"""Run only administrator-selected local checks under the Codex sandbox."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import require


def env():
    keep = {"SYSTEMROOT", "WINDIR", "USERPROFILE", "HOME", "HOMEPATH", "HOMEDRIVE", "TMP",
            "TEMP", "TMPDIR", "PATH", "PATHEXT", "COMSPEC", "LOCALAPPDATA", "APPDATA",
            "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "LANG", "LC_ALL", "USERNAME",
            "CODEX_HOME", "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY"}
    return {k: v for k, v in os.environ.items() if k.upper() in keep} | {
        "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never", "NO_COLOR": "1",
    }


def run_test(executable, cwd, argv, check, timeout):
    check()
    binary = sys.executable if argv[0] == "python" else shutil.which(argv[0])
    cwd = Path(cwd).resolve()
    require(binary and Path(binary).is_absolute() and not Path(binary).resolve().is_relative_to(cwd),
            "Test executable must be installed outside the checkout")
    with TemporaryDirectory(prefix="batchrelay-") as name:
        scratch = Path(name).resolve()
        require(not scratch.is_relative_to(cwd), "Test scratch directory inside checkout")
        # Explicit filesystem grants avoid workspace-write and shared temp access.
        root = json.dumps(scratch.as_posix(), ensure_ascii=False)
        profile = (f"permissions.{scratch.name}=" + '{filesystem={":root"="read",'
                   + root + '="write"},network={enabled=false}}')
        args = [executable, "sandbox", "-c", profile, "--permission-profile", scratch.name,
                "--include-managed-config", "--", binary, *argv[1:]]
        safe = env()
        safe.update(TEMP=str(scratch), TMP=str(scratch), TMPDIR=str(scratch))
        if os.name == "nt":
            # Git for Windows 2.24 cannot init absolute paths under restricted ACLs.
            # Prefer the existing Codex runtime Git only when already on the host PATH.
            git = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/native/git/cmd"
            entries = safe.get("PATH", "").split(os.pathsep)
            if ((git / "git.exe").is_file() and git in map(Path, entries)
                    and not git.resolve().is_relative_to(cwd)):
                safe["PATH"] = str(git) + os.pathsep + safe["PATH"]
        _run(args, cwd, safe, check, timeout)


def _run(args, cwd, safe, check, timeout):
    nt = os.name == "nt"
    if not nt:
        args.insert(2, "macos" if sys.platform == "darwin" else "linux")
    end = time.monotonic() + timeout
    with subprocess.Popen(args, cwd=cwd, env=safe, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          start_new_session=not nt) as proc:
        try:
            while proc.poll() is None:
                check()
                require(time.monotonic() < end, "Sandboxed test timed out")
                time.sleep(.3)
            require(proc.returncode == 0, f"Sandboxed test failed (exit {proc.returncode})")
        finally:
            if proc.poll() is None:
                if nt:
                    subprocess.run(["taskkill.exe", "/T", "/F", "/PID", str(proc.pid)],
                                   capture_output=True, timeout=10)
                else:
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.kill()
