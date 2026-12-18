"""Versioned, local handoff data. The coordinator selects each authorized reference."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat

from . import graph
from .config import paths as validate_paths, require
from .state import staged
from .vcs import _safe_path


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


def validate_policy(value: dict) -> dict:
    """Only an explicit compact policy changes the v0.3 receipt format."""
    require(type(value) is dict and value.get("mode") == "compact"
            and not value.keys() - {"mode", "predecessor_chars"}, "Invalid context policy")
    limit = value.get("predecessor_chars", 800)
    require(type(limit) is int and 160 <= limit <= 3000, "Invalid predecessor text limit")
    return {"mode": "compact", "predecessor_chars": limit}


def _limit(policy):
    if type(policy) is dict and not policy:
        return None
    return validate_policy(policy)["predecessor_chars"]


def _display_paths(paths, allowed):
    require(type(paths) is list and all(type(p) is str for p in paths)
            and len(set(paths)) == len(paths), "Invalid changed file list")
    result = []
    for name in paths:
        _safe_path(None, name)
        if allowed is not None:
            require(any(name.startswith(a) if a.endswith("/") else name == a for a in allowed),
                    "Change outside predecessor scope")
        # Count all changes, including filenames unsuitable for a prompt. Check
        # the entire list against scope, even after the display limit is reached.
        if (len(result) < 5 and len(name) <= 160 and re.fullmatch(r"[\w.-][\w./-]*", name)
                and not _PRIVATE.search(name)
                and not any(graph._DEVICE.fullmatch(part.casefold()) for part in name.split("/"))):
            result.append(name)
    return result


def change_summary(paths: list[str], allowed: list[str]) -> dict:
    """Summarize a worker's own Git delta, never the combined working tree."""
    validate_paths(allowed)
    selected = _display_paths(paths, allowed)
    require(paths, "Expected a nonempty module change")
    return {"count": len(paths), "paths": selected}


def _shorten(report, limit, indirect):
    if indirect:
        report.pop("evidence")
        limit = min(160, limit // 2)
    # Allocate shorter fields first so a long summary cannot crowd out risks.
    for remaining, key in enumerate(sorted(report, key=lambda k: len(report[k]))):
        size = limit // (len(report) - remaining)
        if len(report[key]) > size:
            report[key] = report[key][:size-1] + "…"
        limit -= len(report[key])


def _revision(value):
    require(type(value) is str and re.fullmatch("[0-9a-f]{40}", value),
            "Invalid context commit")
    return value


def _receipt(receipt, limit, *, indirect=False, allowed=None):
    require(type(receipt) is dict and type(receipt.get("report")) is dict
            and type(receipt.get("passed")) is int and receipt["passed"] >= 0,
            "Invalid predecessor receipt")
    # Filter before truncating to catch secrets even at the end of long lines.
    report = publishable(receipt["report"])
    result = dict(report=report, passed=receipt["passed"],
                  integrated=_revision(receipt.get("integrated")))
    if limit is None:
        seconds = receipt.get("seconds")
        require(type(seconds) in (float, int) and 0 <= seconds < 10**12
                and math.isfinite(seconds), "Invalid predecessor duration")
        result.update(base=_revision(receipt.get("base")), head=_revision(receipt.get("head")),
                      seconds=seconds)
    else:
        _shorten(report, limit, indirect)
        if "changes" in receipt:
            changes = receipt["changes"]
            require(type(changes) is dict and type(changes.get("count")) is int
                    and changes["count"] > 0 and type(changes.get("paths")) is list
                    and len(changes["paths"]) <= min(5, changes["count"]),
                    "Invalid predecessor changes")
            result["changes"] = dict(count=changes["count"],
                                     paths=_display_paths(changes["paths"], allowed))
    return result


def compact_summaries(summaries: dict, policy: dict) -> dict:
    """Project verified receipts for the checkpoint or repair writer."""
    limit = _limit(policy)
    require(type(summaries) is dict and len(summaries) <= 32 and all(
        type(name) is str and graph._ID.fullmatch(name) and not graph._DEVICE.fullmatch(name)
        for name in summaries), "Invalid module summary mapping")
    return {k: _receipt(v, limit) for k, v in summaries.items()}


def _module_fields(module):
    return {k: v for k, v in module.items() if k not in ("tests", "acceptance")}


def worker_payload(assignment: dict, module: dict, base: str,
                   predecessor_receipts: dict, policy: dict, *, paos=False) -> dict:
    """Build a detached, module-local view from the pinned shared assignment."""
    limit = _limit(policy)
    require(type(assignment) is dict and type(assignment.get("task")) is dict
            and type(module) is dict and type(module.get("id")) is str,
            "Invalid worker assignment")
    task, name = assignment["task"], module["id"]
    require("modules" in task, "Missing assignment modules")
    graph.validate_task(task, paos=paos)
    modules = {m["id"]: m for m in task["modules"]}
    require(name in modules and _module_fields(modules[name]) == _module_fields(module),
            "Worker differs from pinned assignment")
    deps = graph.schedule(task["modules"])
    predecessors = graph.ancestors(deps, name)
    require(type(predecessor_receipts) is dict and set(predecessors) == predecessor_receipts.keys(),
            "Wrong predecessor receipt set")
    receipts = {p: _receipt(predecessor_receipts[p], limit, indirect=p not in deps[name],
                            allowed=modules[p]["allowed"]) for p in predecessors}

    # PAOS brief.acceptance is required explanatory text. Only task and module
    # acceptance arrays are private coordinator commands.
    shared = {k: assignment[k] for k in ("batch", "repo", "base", "minutes", "brief", "identity",
              "project_context", "previous_verified_handover", "constraints") if k in assignment}
    selected = _module_fields(modules[name])
    local = {k: task[k] for k in ("goal", "context", "constraints") if k in task}
    local["allowed"] = selected["allowed"]
    if selected.get("consumes"):
        local["contracts"] = {k: task["contracts"][k] for k in selected["consumes"]}
    shared.update(task=local, module=selected)
    payload = dict(assignment=shared, module_base=_revision(base), predecessors=receipts)
    try:
        return json.loads(json.dumps(payload, ensure_ascii=False, allow_nan=False))
    except (ValueError, TypeError, RecursionError):
        raise RuntimeError("Invalid context payload") from None
