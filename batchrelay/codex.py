"""A single bounded Codex CLI turn. Keep all raw agent output private."""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from typing import Callable
from uuid import UUID


_COUNTERS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
_usage_sink: ContextVar[Callable[[dict[str, int]], None] | None] = ContextVar(
    "codex_usage_sink", default=None
)


@contextmanager
def capture_usage(callback: Callable[[dict[str, int]], None]):
    """Observe only reported counters from successful turns in this caller's context."""
    token = _usage_sink.set(callback)
    try:
        yield
    finally:
        _usage_sink.reset(token)


def _native(path: str) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute() or candidate.suffix.lower() in (".bat", ".cmd"):
        raise RuntimeError("Expected an absolute path to the native Codex CLI")
    try:
        binary = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise RuntimeError("Native Codex CLI unavailable") from None
    if (not binary.is_file() or not os.access(binary, os.X_OK)
            or binary.suffix.lower() in (".bat", ".cmd")
            or (os.name == "nt" and binary.suffix.lower() != ".exe")):
        raise RuntimeError("Expected an executable native Codex CLI")
    return binary


def resolve_codex() -> str:
    """Select once per coordinator. A broken operator pin must never fall back."""
    if "BATCHRELAY_CODEX" in os.environ:
        return str(_native(os.environ["BATCHRELAY_CODEX"]))
    path = shutil.which("codex.exe" if os.name == "nt" else "codex")
    if not path:
        raise RuntimeError("Native Codex CLI unavailable, set BATCHRELAY_CODEX")
    return str(_native(path))


def _environment() -> dict[str, str]:
    # Reuse the local Codex login, never the coordinator's tokens or MCP pipes.
    inherited = set("""
        HOME USERPROFILE USER USERNAME HOMEDRIVE HOMEPATH LOCALAPPDATA APPDATA
        PATH SYSTEMDRIVE WINDIR SYSTEMROOT COMSPEC PATHEXT PROGRAMDATA USERDOMAIN
        PROGRAMFILES PROGRAMFILES(X86) PROGRAMW6432 PSMODULEPATH TMP TEMP TMPDIR
        COMMONPROGRAMFILES COMMONPROGRAMFILES(X86) ALLUSERSPROFILE COMPUTERNAME
        CODEX_HOME CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY CODEX_POWERSHELL_PATH
        LC_ALL LC_CTYPE LANG TERM
    """.split())
    env = {k: v for k, v in os.environ.items() if k.upper() in inherited}
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never",
               GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="credential.helper", GIT_CONFIG_VALUE_0="")
    return env


def _stop(process: subprocess.Popen) -> None:
    if os.name == "nt":
        if process.poll() is None:
            killer = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
            try:
                subprocess.run([str(killer), "/PID", str(process.pid), "/T", "/F"],
                               timeout=10, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
            except (OSError, subprocess.TimeoutExpired):
                pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.kill()
    process.wait(timeout=10)


def _check_id(value: str) -> None:
    if not isinstance(value, str) or len(value) != 36:
        raise RuntimeError("Invalid Codex thread ID")
    try:
        valid = str(UUID(value)) == value
    except ValueError:
        valid = False
    if not valid:
        raise RuntimeError("Invalid Codex thread ID")


class _Turn:
    def __init__(self, expected, on_thread):
        self.expected = expected
        self.on_thread = on_thread
        self.thread = self.answer = None
        self.started = self.done = False
        self.usage = {}

    def event(self, line: bytes):
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            raise RuntimeError("Malformed Codex event") from None
        if not isinstance(data, dict) or self.done or not isinstance(data.get("type"), str):
            raise RuntimeError("Unexpected Codex event")
        kind = data["type"]
        if kind in ("error", "turn.failed"):
            raise RuntimeError("Codex reported a failed turn")
        if kind == "thread.started":
            actual = data.get("thread_id")
            _check_id(actual)
            if self.thread or (self.expected and self.expected != actual):
                raise RuntimeError("Codex thread changed unexpectedly")
            self.thread = actual
            self.on_thread(actual)
        elif kind == "turn.started" and self.thread and not self.started:
            self.started = True
        elif kind == "turn.completed" and self.started and self.answer:
            self.done = True
            usage = data.get("usage")
            if isinstance(usage, dict):
                self.usage = {key: usage[key] for key in _COUNTERS
                              if type(usage.get(key)) is int and usage[key] >= 0}
        elif kind.startswith("item.") and self.started and isinstance(data.get("item"), dict):
            item = data["item"]
            if (kind == "item.completed" and item.get("type") == "agent_message"
                    and item.get("phase") == "final_answer"):
                if self.answer or not isinstance(item.get("text"), str) or not item["text"].strip():
                    raise RuntimeError("Ambiguous Codex final answer")
                self.answer = item["text"]
        else:
            raise RuntimeError("Incomplete or unexpected Codex event sequence")

    def finish(self, returncode: int) -> tuple[str, str]:
        if returncode or not self.done:
            raise RuntimeError(f"Codex turn did not finish cleanly (exit {returncode})")
        # Finish on the caller thread after validating the entire JSONL stream.
        callback = _usage_sink.get()
        usage, self.usage = self.usage, {}
        if usage and callback is not None:
            try:
                callback(usage)
            except Exception:
                # Optional telemetry must not change delivery or expose callback errors.
                pass
        return self.thread, self.answer


_DISABLED = [arg for feature in ("apps", "plugins", "computer_use", "hooks",
                                 "multi_agent", "multi_agent_v2")
             for arg in ("--disable", feature)]


class Codex:
    def __init__(self, executable: str):
        self.executable = executable

    def probe(self) -> str:
        """Exercise local parsers and login without starting a model turn."""
        def inspect(args, label):
            try:
                result = subprocess.run(args, cwd=cwd, env=_environment(), timeout=25,
                                        stdin=subprocess.DEVNULL, capture_output=True)
            except (OSError, subprocess.TimeoutExpired):
                raise RuntimeError(f"Codex {label} check failed") from None
            if result.returncode:
                raise RuntimeError(f"Codex {label} check failed")
            return result.stdout

        with tempfile.TemporaryDirectory(prefix="batchrelay-cli-") as folder:
            cwd = Path(folder).resolve()
            exe = str(_native(self.executable))
            raw = inspect([exe, "--version"], "version").strip()
            match = re.fullmatch(rb"codex-cli ([0-9][0-9A-Za-z.+-]{0,79})", raw)
            if not match:
                raise RuntimeError("Unexpected Codex version response")
            # --help alone accepts unknown feature names.
            inspect([exe, "--no-daemon", *_DISABLED, "features", "list"], "feature flags")
            for label, tid in (("exec", None), ("exec resume", str(UUID(int=1)))):
                command = self._command(cwd, tid is not None, tid)
                inspect([*command[:-1], "--help"], label)
            inspect([exe, "login", "status"], "login")
            return match[1].decode("ascii")

    def _command(self, cwd, writable, thread_id, scratch=None):
        binary = _native(self.executable)
        if binary.is_relative_to(cwd.resolve()):
            raise RuntimeError("Codex must be a native CLI installed outside the checkout")
        if (cwd / ".codex" / "config.toml").exists():
            raise RuntimeError("Refusing checkout-supplied Codex configuration")
        mode = "workspace-write" if writable else "read-only"
        args = [str(binary), "--no-daemon", "-a", "never", "exec",
                "--ignore-user-config", "--json", "-C", str(cwd.resolve()), "--sandbox", mode]
        args.extend(_DISABLED)
        if thread_id is not None:
            _check_id(thread_id)
            args.append("resume")
        # Resume has its own flag parser. Explicitly set the per-turn policy there too.
        for override in ('approval_policy="never"', f'sandbox_mode="{mode}"',
                         'web_search="disabled"', 'sandbox_workspace_write.network_access=false',
                         'sandbox_workspace_write.exclude_tmpdir_env_var=true',
                         'sandbox_workspace_write.exclude_slash_tmp=true'):
            args.extend(["-c", override])
        if scratch:
            if not writable or Path(scratch).resolve().is_relative_to(cwd.resolve()):
                raise RuntimeError("Invalid Codex scratch directory")
            value = json.dumps(scratch, ensure_ascii=False)
            args.extend(["-c", f"sandbox_workspace_write.writable_roots=[{value}]"])
            for key in ("TMP", "TEMP", "TMPDIR"):
                args.extend(["-c", f"shell_environment_policy.set.{key}={value}"])
        if os.name == "nt":
            # Use Codex's pre-provisioned Windows sandbox with a separate sandbox user.
            args.extend(["-c", 'windows.sandbox="elevated"'])
        if thread_id is not None:
            args.append(thread_id)
        return args + ["-"]

    def run(self, cwd: Path, prompt: str, writable: bool, thread_id: str | None,
            on_thread: Callable[[str], None], checkpoint: Callable[[], None],
            timeout: int) -> tuple[str, str]:
        deadline = time.monotonic() + timeout

        def check():
            checkpoint()
            if time.monotonic() >= deadline:
                raise RuntimeError("Codex turn timed out")

        check()
        if writable and Path(tempfile.gettempdir()).resolve().is_relative_to(cwd.resolve()):
            raise RuntimeError("Scratch directory must be outside the checkout")
        with (tempfile.TemporaryDirectory(prefix="batchrelay-turn-") if writable
              else nullcontext()) as folder:
            scratch = str(Path(folder).resolve()) if folder else None
            args = self._command(cwd, writable, thread_id, scratch)
            env = _environment()
            if scratch:
                env.update(TMP=scratch, TEMP=scratch, TMPDIR=scratch)
            return self._execute(args, cwd, env, prompt, thread_id, on_thread, check)

    def _execute(self, args, cwd, env, prompt, thread_id, on_thread, check):
        turn = _Turn(thread_id, on_thread)
        try:
            process = subprocess.Popen(
                args, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except OSError:
            raise RuntimeError("Could not start the Codex CLI") from None

        # Windows pipes cannot be selected. Keep the control thread responsive even
        # when the CLI stalls before reading stdin or while streaming an event.
        lines = queue.Queue(maxsize=16)
        halt = threading.Event()

        def emit(line):
            while not halt.is_set():
                try:
                    lines.put(line, timeout=0.2)
                    return
                except queue.Full:
                    pass

        def stream():
            try:
                with process.stdout, process.stdin:
                    process.stdin.write(prompt.encode("utf-8"))
                    process.stdin.close()
                    while not halt.is_set():
                        line = process.stdout.readline(8 * 1024 * 1024)
                        if not line:
                            emit(None)
                            return
                        if not line.endswith(b"\n"):
                            break
                        emit(line)
            except (ValueError, OSError):
                pass
            emit(b"")

        reader = threading.Thread(target=stream, daemon=True)
        try:
            reader.start()
            while True:
                check()
                try:
                    line = lines.get(timeout=0.2)
                except queue.Empty:
                    continue
                if line is None:
                    break
                turn.event(line)
            while process.poll() is None:
                check()
                time.sleep(0.05)
            check()
            return turn.finish(process.returncode)
        except BaseException:
            _stop(process)
            raise
        finally:
            halt.set()
            reader.join(timeout=2)
