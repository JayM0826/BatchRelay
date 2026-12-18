"""Versioned, local handoff data. The coordinator selects each authorized reference."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from .state import staged


_LIMIT = 1024 * 1024
_KEY = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,95}")
_DEVICE = re.compile(r"con|prn|aux|nul|(?:com|lpt)[0-9]", re.I)


def _linked(info):
    return (stat.S_ISLNK(info.st_mode) or
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _directory(folder, create):
    # Reject junctions as well as symlinks, including ancestors above the batch.
    for part in (*reversed(folder.parents), folder):
        try:
            info = part.lstat()
        except FileNotFoundError:
            if not create:
                raise
            part.mkdir(mode=0o700, exist_ok=True)
            info = part.lstat()
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            raise RuntimeError("Unsafe context directory")


def _encode(key, payload):
    if type(payload) is not dict:
        raise RuntimeError("Invalid context payload")
    envelope = {"schema": 1, "key": key, "payload": payload}
    raw = json.dumps(envelope, sort_keys=True, ensure_ascii=False,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > _LIMIT:
        raise RuntimeError("Context too large")
    return raw


class Context:
    """A reference pins both a logical key and a canonical JSON document."""

    def __init__(self, root: Path):
        if ".." in root.parts:
            raise RuntimeError("Unsafe context root")
        self.root = root.absolute()

    def _path(self, key, ref, create):
        if type(key) is not str or not _KEY.fullmatch(key) or _DEVICE.fullmatch(key):
            raise RuntimeError("Invalid context key")
        if type(ref) is not str or not re.fullmatch("[0-9a-f]{64}", ref):
            raise RuntimeError("Invalid context reference")
        folder = self.root / key
        _directory(folder, create)
        return folder / (ref + ".json")

    def put(self, key: str, payload: dict) -> str:
        raw = _encode(key, payload)
        ref = hashlib.sha256(raw).hexdigest()
        path = self._path(key, ref, True)
        with staged(path.parent, raw) as tmp:
            # Only publish if absent. On POSIX rename would overwrite.
            try:
                if os.name == "nt":
                    os.rename(tmp, path)
                else:
                    os.link(tmp, path)
            except FileExistsError:
                self.get(key, ref)  # Never overwrite a corrupt version.
        return ref

    def get(self, key: str, ref: str) -> dict:
        try:
            path = self._path(key, ref, False)
            info = path.lstat()
            if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_size > _LIMIT:
                raise RuntimeError("Unsafe context file")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(path, flags), "rb") as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    raise RuntimeError("Context changed during read")
                raw = stream.read(_LIMIT + 1)
            if hashlib.sha256(raw).hexdigest() != ref:
                raise RuntimeError("Context hash mismatch")
            payload = json.loads(raw.decode("utf-8"))["payload"]
            if _encode(key, payload) != raw:
                raise RuntimeError("Context key or schema mismatch")
            return payload
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            raise RuntimeError("Missing or invalid context version") from None


# Drop the whole field on a sensitive literal, including text after spaces or
# line breaks. This is a precaution, not a general secret or prompt classifier.
_PRIVATE = re.compile(
    r"(?<![a-z0-9_.-])[/\\]|[a-z]:[/\\]|://|"  # absolute paths and URLs
    r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|"
    r"session|thread[-_ ]?id|thread\s*[:=]|bearer|authorization|credentials?|passw(?:or)?d|"
    r"\bbasic\s+[a-z0-9+/]{12,}|[\"']role[\"']\s*:|transcript|chat[-_ ]?log|"
    r"secret|token|api[-_ ]?key|access[-_ ]?key|private[-_ ]?key|"
    r"gh[pousr]_|github_pat_|\bsk-|xox[baprs]-|(?:AKIA|ASIA)[A-Z0-9]{16}|"
    r"eyJ[\w-]+\.[\w-]+\.|(?:user|system|developer|assistant|tool)\s*[:：]|"
    r"会话|令牌|密码|密钥|凭据|[\x00-\x08\x0b\x0c\x0e-\x1f]",
    re.I,
)


def publishable(report: dict) -> dict:
    """Forward only short, untrusted handoff fields, never the full report."""
    result = {}
    for key in ("summary", "evidence", "risks"):
        value = report.get(key)
        if type(value) is not str or _PRIVATE.search(value):
            result[key] = "[redacted]"
        else:
            result[key] = " ".join(value.split())[:600]
    return result
