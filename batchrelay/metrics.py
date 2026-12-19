"""Local observations only. No metric is evidence for a delivery decision."""
from collections import Counter, defaultdict
from contextlib import contextmanager, suppress
import math
import re
import sys

from . import __version__, history
from .analysis import analyze
from .config import require
from .events import Recorder, _valid as _valid_event, read_events
from .graph import waves
from .state import Journal, lock


_PHASES = set("""
    claimed verified opening assigned acknowledging acknowledged revisiting developing
    module_wave integrating wave_integrated checkpoint_reported reported repair_reported
    candidate tested reviewing reviewed revising publishing pushed requesting_pr pr_open merging merged
    reconciling handover complete
""".split())


def _count(n, maximum=2**63 - 1):
    return n if type(n) is int and 0 <= n <= maximum else None


def _seconds(n):
    return type(n) in (int, float) and 0 <= n < 10**12 and math.isfinite(n)


def _pipeline(data, turns):
    """Only aggregate the local journal. Early work lives in separate logs."""
    record = data.get("pipeline")
    if type(record) is not dict:
        return None
    # At most one early call per local module and 720 minutes per batch.
    deps = data.get("dependencies")
    early = _count(record.get("early_turns"), len(deps) if deps is not None else 32)
    if early is not None and turns is not None and early > turns:
        early = None
    names = record.get("adopted")
    adopted = None
    if (type(names) is list and len(names) <= 32
            and (early is None or len(names) <= early)
            and all(_valid_event("ready", {"module": name}, False)
                    and (deps is None or name in deps) for name in names)
            and len(set(names)) == len(names)):
        adopted = len(names)
    active = record.get("early_s")
    overlap = record.get("overlap_s")
    if not _seconds(active) or active > 720 * 60:
        active = None
    if not _seconds(overlap) or overlap > (active if active is not None else 720 * 60):
        overlap = None
    # A launch window covers at most seven future batches of 32 modules.
    return dict(early_turns=early, adopted=adopted, early_s=active, overlap_s=overlap,
                started=_count(record.get("started"), 7 * 32),
                peak_slots=_count(record.get("peak_slots"), 8))


def _phases(data):
    entries = data.get("history", [])
    totals = Counter()
    for (phase, begin), (_, end) in zip(entries, entries[1:]):
        if not (_seconds(begin) and _seconds(end) and begin <= end):
            return None, {}
        if phase in _PHASES:
            totals[phase] += end - begin
    # A running journal has no known end. Recovery gaps count toward delivery
    # latency, never toward worker time. 'elapsed' in old handovers stops early.
    end = entries and (entries[-1][0] == "complete" or data.get("halt"))
    elapsed = entries[-1][1] - entries[0][1] if end and len(entries) > 1 else None
    return (round(elapsed, 6) if elapsed is not None else None,
            {key: round(value, 6) for key, value in totals.items()})


def _graph(deps, spans):
    """DAG width by maximum matching on transitive closure (Dilworth)."""
    require(len(deps) <= 32, "Invalid recorded module count")
    groups = waves(deps)
    ancestors, longest = {}, {}
    times = {s["module"]: s["end_s"] - s["start_s"] for s in spans
             if s["kind"] == "module" and s["ok"]}
    for group in groups:
        for name in group:
            ancestors[name] = set(deps[name]).union(*(ancestors[p] for p in deps[name]))
            if name in times and all(p in longest for p in deps[name]):
                longest[name] = times[name] + max((longest[p] for p in deps[name]), default=0)

    matched = {}

    def link(node, seen):
        for prior in ancestors[node]:
            if prior not in seen:
                seen.add(prior)
                if prior not in matched or link(matched[prior], seen):
                    matched[prior] = node
                    return True
        return False

    for name in deps:
        link(name, set())
    critical = round(max(longest.values()), 6) if deps and len(longest) == len(deps) else None
    return (len(groups), max(map(len, groups), default=0),
            dict(max_width=len(deps) - len(matched), edges=sum(map(len, deps.values())),
                 critical_path_s=critical))


def _quality(data, events, spans, full):
    tests = [s for s in spans if s["kind"] == "test"]
    suites = [s for s in spans if s.get("stage") == "test_suite"]
    verdicts = [e["verdict"] for e in events if e["kind"] == "review"]
    repairs = len(data.get("revisions", []))
    first = verdicts[0] == "approve" if full and verdicts else None
    return dict(
        tests_passed=sum(s["ok"] for s in tests) if full else None,
        tests_failed=sum(not s["ok"] for s in tests) if full else None,
        candidate_groups=_count(data.get("passed")),
        first_test_pass=suites[0]["ok"] if full and suites else None,
        first_review_pass=first, reviews=len(verdicts) if full else None,
        repairs=repairs, changed_files=len(data["paths"]) if "paths" in data else None,
        repair_s=round(sum(s["end_s"] - s["start_s"] for s in spans
                           if s.get("stage") == "repair"), 6) if full else None,
        failed_turns=sum(not s["ok"] for s in spans if s["kind"] == "turn") if full else None,
    )


def _usage(events, turns):
    """Never treat missing usage as zero, or count cached/reasoning tokens twice."""
    reports = [e for e in events if e["kind"] == "usage"]
    result = dict(reported_turns=len(reports))
    for name in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"):
        values = [r[name] for r in reports if name in r]
        result[name] = sum(values) if values and len(values) == turns else None
    sizes = [e["prompt_bytes"] for e in events if e["kind"] == "turn_start" and "prompt_bytes" in e]
    result["prompt_bytes"] = sum(sizes) if sizes and len(sizes) == turns else None
    return result


def _duration(spans):
    if not spans:
        return None
    return round(math.fsum(s["end_s"] - s["start_s"] for s in spans), 6)


def _modules(events, spans):
    """Only worker measurements tied to a recorded module, never journal labels."""
    activity, calls = defaultdict(list), defaultdict(list)
    for span in spans:
        if "module" in span:
            activity[span["module"]].append(span)
    for e in events:
        if e.get("role") == "worker" and "module" in e and e["kind"] in ("turn_start", "usage"):
            calls[e["module"]].append(e)
    result = {}
    for name, group in sorted(activity.items()):
        workers = [s for s in group if s.get("role") == "worker"]
        modules = [s for s in group if s["kind"] == "module"]
        integrations = [s for s in group if s["kind"] == "integrate"]
        tests = [s for s in group if s["kind"] == "test" and s.get("scope") == "module"]
        result[name] = dict(
            turns=len(workers), **_usage(calls[name], len(workers)),
            completed=modules[-1]["ok"] if modules else None,
            integrated=integrations[-1]["ok"] if integrations else None,
            tests_passed=sum(t["ok"] for t in tests), tests_failed=sum(not t["ok"] for t in tests),
            worker_s=_duration(workers), module_s=_duration(modules), test_s=_duration(tests),
        )
    return result


def _ci(events):
    """Polls replace earlier snapshots of one run attempt, even across restarts."""
    latest = {(e["run_id"], e["attempt"]): e for e in events if e["kind"] == "ci"}

    def totals(rows):
        counts = Counter(row["result"] for row in rows)
        result = dict(attempts=len(rows), success=counts["success"],
                      failed=counts["failed"], pending=counts["pending"])
        for name in ("queue", "execution"):
            key = name + "_s"
            values = [r[key] for r in rows if r.get(key) is not None]
            result[name + "_samples"] = len(values)
            result[key] = round(math.fsum(values), 6) if values else None
        return result

    rows = list(latest.values())
    return totals(rows) | {"by_event": {
        event: totals([r for r in rows if r["event"] == event])
        for event in ("push", "pull_request")
    }}


def _delivery(events, spans, full):
    # A legacy history has no observations of these features. In particular,
    # missing CI and partial or interrupted telemetry cannot establish zero wait.
    early = [s for s in spans if s.get("scope") == "early"]
    concurrent = [s for s in spans if s.get("scope") == "ci_check"]
    stages = [s for s in spans if s.get("stage") == "reconcile"]
    reconciled = [e["changed"] for e in events if e["kind"] == "reconcile"]
    return dict(
        module_metrics=_modules(events, spans) if full else None,
        ci_checks=(dict(passed=sum(s["ok"] for s in concurrent),
                        failed=sum(not s["ok"] for s in concurrent),
                        elapsed_s=_duration(concurrent)) if full and concurrent else None),
        early_tests=(dict(passed=sum(s["ok"] for s in early),
                          failed=sum(not s["ok"] for s in early),
                          elapsed_s=_duration(early)) if full and early else None),
        ci=_ci(events) if full and any(e["kind"] == "ci" for e in events) else None,
        reconciliations=(dict(attempts=len(stages) if stages else None,
                              count=len(reconciled), changed=sum(reconciled),
                              elapsed_s=_duration(stages)) if full and (stages or reconciled) else None),
    )


def _folder(j):
    return j.root / "metrics" / f"batch-{j.n:03d}"


def snapshot(j, *, recorded=True):
    """Project only allowlisted measurements. Do not copy arbitrary journal values."""
    d = j.data
    require(d and d["batch"] == j.n, "Missing or mismatched batch journal")
    events, valid = read_events(_folder(j))
    runs = [e for e in events if e["kind"] == "run"]
    stops = [e for e in events if e["kind"] == "stop"]
    legacy = not events and "metrics_schema" not in d
    status = "complete" if d["phase"] == "complete" else "halted" if d.get("halt") else "incomplete"
    turns = _count(d.get("turns", 0 if runs and not runs[0].get("recovery") else None))
    pipeline = _pipeline(d, turns)
    early = pipeline["early_turns"] if pipeline else 0
    if status == "halted" and runs and (not stops or runs[-1]["seq"] > stops[-1]["seq"]):
        # The last halt stays in the durable journal during recovery.
        status = "incomplete"
    full = bool(valid and recorded and runs and stops and events[0] is runs[0]
                and events[-1] is stops[-1] and not runs[0].get("recovery")
                and [e["kind"] for e in events if e["kind"] in ("run", "stop")]
                == ["run", "stop"] * len(runs)
                and stops[-1].get("ok") == (status == "complete")
                and early is not None
                and sum(e["kind"] == "turn_start" for e in events) + early == turns)
    coverage = "legacy" if legacy else "full" if full else "partial"
    elapsed, phases = _phases(d)
    if status == "incomplete":
        elapsed = None
    limit = _count(d.get("pool_limit", 1)) or 1
    concurrency, timeline = analyze(events, limit)
    spans = timeline["spans"]
    groups, width, graph_stats = _graph(d.get("dependencies", {}), spans if full else [])
    schedule = timeline["scheduling"] | graph_stats
    if not full:
        schedule.update(queue_s={}, wait_s={}, cpu_peak_percent=None, min_free_mib=None)
        timeline["segments"] = []
    previous_peak = _count(d.get("peak_slots"))
    # A failed wider wave may have dispatched more jobs than any integrated wave.
    schedule["peak_slots"] = max(previous_peak or 0, schedule["peak_slots"]) if full else previous_peak
    if full and elapsed and concurrency["worker_window_s"]:
        concurrency["batch_overlap_ratio"] = round(concurrency["overlap_s"] / elapsed, 6)
    else:
        concurrency["batch_overlap_ratio"] = None
    ready = min(limit, width)
    schedule["peak_vs_wave_limit"] = (round(concurrency["peak_workers"] / ready, 6)
                                      if ready and full else None)
    summary = dict(
        schema=1, batch=j.n, status=status, coverage=coverage,
        version=runs[0].get("version") if runs else None,
        mode=runs[0].get("mode") if runs else None,
        codex_version=next((e["codex_version"] for e in runs if "codex_version" in e), None),
        started=d.get("started") if _seconds(d.get("started")) else None,
        elapsed_s=elapsed, phase_s=phases, pool_limit=limit,
        modules=len(d.get("dependencies", {})), waves=groups, max_ready=width,
        recorded_peak_workers=_count(d.get("peak_workers")),
        sessions=len(d.get("sessions", {})), turns=turns,
        repairs=len(d.get("revisions", [])), recovery_count=len(runs) - 1 if full else None,
        concurrency=concurrency if full else None, quality=_quality(d, events, spans, full),
        # Early calls are charged to this batch but their usage is not observed here.
        usage=(_usage(events, None if early else turns) if full
               else _usage([], None) | {"reported_turns": None}),
        scheduling=schedule,
        stop_reason=stops[-1].get("reason") if full else None,
        **_delivery(events, spans, full),
    )
    if pipeline is not None:
        summary["pipeline"] = pipeline
    timeline.update(schema=1, batch=j.n, coverage=coverage, scheduling=schedule)
    return summary, timeline


def _reason(error):
    if isinstance(error, KeyboardInterrupt):
        return "interrupted"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, RuntimeError):
        message = str(error)
        if "timed out" in message or "deadline exceeded" in message:
            return "timeout"
        if message == "Stopped by operator":
            return "stopped"
        if message == "Sibling module failed":
            return "cancelled"
    return "error"


def public_version(version):
    """Discard private build metadata. Unknown optional versions do not lose the run."""
    public = version.partition("+")[0] if isinstance(version, str) else ""
    if len(public) <= 40 and re.fullmatch(r"\d+\.\d+\.\d+(?:-(?:alpha|beta|rc)\.?\d+)?", public, re.ASCII):
        return public
    return None


@contextmanager
def record_batch(j, recovery, mode, version):
    """Keep authoritative state and any original coordinator failure intact."""
    j.metrics = Recorder(_folder(j), recover=recovery)
    public = public_version(version)
    metadata = {"codex_version": public} if public else {}
    j.metrics.emit("run", recovery=recovery, version=__version__, mode=mode, **metadata)
    reason = "complete"
    try:
        yield
    except BaseException as exc:
        reason = _reason(exc)
        raise
    finally:
        j.metrics.emit("stop", ok=reason == "complete", reason=reason)
        try:
            summary, timeline = snapshot(j, recorded=j.metrics.complete)
            history.publish(j.root, summary, timeline)
        except Exception:
            with suppress(Exception):
                print("Could not publish local metrics. Use history --rebuild.", file=sys.stderr)


def journal_numbers(root):
    names = (path.parent.name for path in root.glob("*/state.json"))
    return sorted(int(n) for n in names if n.isascii() and n.isdecimal() and not n.startswith("0"))


def rebuild(root):
    """Regenerate local reports from journal evidence, never replay work."""
    with lock(root):
        snapshots = [snapshot(Journal(root, n)) for n in journal_numbers(root)]
        require(snapshots, "No local batch journals")
        history.rebuild_reports(root, snapshots)
