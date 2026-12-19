"""Run only administrator-selected local checks under the Codex sandbox."""
from contextlib import contextmanager
import errno
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import require
from .state import home


_WINDOWS = os.name == "nt"
_SLOTS = 8


def _try_lock(stream, read_only):
    """Each reader locks one byte. One writer locks the entire range."""
    import msvcrt
    width = 1 if read_only else _SLOTS
    for offset in range(0, _SLOTS, width):
        stream.seek(offset)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, width)
        except OSError as exc:
            if exc.errno != errno.EACCES:
                raise
        else:
            return True
    return False


@contextmanager
def _slot(cwd, read_only, check, timeout):
    """Keep Windows scratch ACL changes apart even across local coordinators."""
    if not _WINDOWS:
        yield
        return
    # Never lock the checkout, a sandbox scratch directory or a plan-selected path.
    folder = home().resolve()
    require(not folder.is_relative_to(cwd), "Sandbox lock directory inside checkout")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / "sandbox.lock"
    if os.path.lexists(path):
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
                not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                "Invalid sandbox lock")
    # Closing the handle releases its locks, including on process termination.
    # Never unlink the file: another process may already have it open.
    deadline = time.monotonic() + timeout
    with path.open("a+b") as stream:
        while not _try_lock(stream, read_only):
            check()
            require(time.monotonic() < deadline, "Sandbox admission timed out")
            time.sleep(.1)
        check()
        yield


def env():
    keep = {"SYSTEMROOT", "WINDIR", "USERPROFILE", "HOME", "HOMEPATH", "HOMEDRIVE", "TMP",
            "TEMP", "TMPDIR", "PATH", "PATHEXT", "COMSPEC", "LOCALAPPDATA", "APPDATA",
            "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "LANG", "LC_ALL", "USERNAME",
            "CODEX_HOME", "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY"}
    return {k: v for k, v in os.environ.items() if k.upper() in keep} | {
        "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never", "NO_COLOR": "1",
    }


def run_test(executable, cwd, argv, check, timeout, *, read_only=False):
    check()
    require(type(read_only) is bool, "Invalid sandbox access")
    binary = sys.executable if argv[0] == "python" else shutil.which(argv[0])
    cwd = Path(cwd).resolve()
    require(binary and Path(binary).is_absolute() and not Path(binary).resolve().is_relative_to(cwd),
            "Test executable must be installed outside the checkout")
    with _slot(cwd, read_only, check, timeout), TemporaryDirectory(prefix="batchrelay-") as name:
        scratch = Path(name).resolve()
        require(not scratch.is_relative_to(cwd), "Test scratch directory inside checkout")
        # Explicit filesystem grants avoid workspace-write and shared temp access.
        grant = "" if read_only else ',' + json.dumps(scratch.as_posix(), ensure_ascii=False) + '="write"'
        profile = (f"permissions.{scratch.name}=" + '{filesystem={":root"="read"'
                   + grant + '},network={enabled=false}}')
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
        check()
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
