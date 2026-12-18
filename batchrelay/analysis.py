"""Compute wall-clock concurrency from validated events, without replaying a batch."""
from collections import Counter
import math


_SPAN_FIELDS = {
    "turn": ("role", "module", "writable", "resume", "prompt_bytes"),
    "module": ("module", "wave"),
    "prepare": ("module", "wave"),
    "integrate": ("module", "wave"),
    "test": ("module", "scope", "group", "attempt"),
    "stage": ("stage",),
}


def _seconds(totals):
    return {str(key): round(value, 6) for key, value in sorted(totals.items())}


def _sweep(intervals, limit):
    # Half-open turns [start, end). Apply simultaneous changes together so that a
    # handoff at one timestamp cannot create a fictitious peak.
    changes, workers = Counter(), Counter()
    for start, end, name in intervals:
        if not math.isfinite(start) or not math.isfinite(end) or end < start:
            raise ValueError("Invalid worker interval")
        changes[start] += 1
        changes[end] -= 1
        workers[name] += end - start

    times = sorted(changes)
    window = times[-1] - times[0] if times else 0.0
    histogram = Counter({0: 0.0})
    segments = []
    active = 0
    for start, end in zip(times, times[1:]):
        active += changes[start]
        histogram[active] += end - start
        segments.append({"start_s": start, "end_s": end, "workers": active})

    overlap = math.fsum(seconds for n, seconds in histogram.items() if n >= 2)
    agent = math.fsum(workers.values())
    peak = max(histogram)
    return {
        "peak_workers": peak,
        "worker_window_s": round(window, 6),
        "overlap_s": round(overlap, 6),
        "overlap_ratio": round(overlap / window, 6) if window else None,
        "agent_s": round(agent, 6),
        "avg_workers": round(agent / window, 6) if window else None,
        "utilization": (round(agent / (window * limit), 6)
                        if window and limit and limit >= peak else None),
        "histogram_s": _seconds(histogram),
        "worker_s": _seconds(workers),
    }, segments


def concurrency_metrics(intervals: list[tuple[float, float, str]], limit: int) -> dict:
    """Measure development turns using the same accounting as the local benchmark."""
    return _sweep(intervals, limit)[0]


def _spans(events):
    opened, finished = {}, []
    for index, event in enumerate(events):
        kind = event["kind"]
        if kind in ("run", "stop"):
            # An interrupted span never acquires an end in a later process.
            opened.clear()
        base, _, edge = kind.rpartition("_")
        if base not in _SPAN_FIELDS or "span" not in event:
            continue
        key = (base, event["span"])
        if edge == "start":
            opened[key] = (index, event)
        elif edge == "end" and key in opened:
            order, start = opened.pop(key)
            if event["t"] < start["t"]:
                continue
            fields = {k: start[k] for k in _SPAN_FIELDS[base] if k in start}
            finished.append((order, dict(kind=base, start_s=start["t"], end_s=event["t"],
                                         ok=event["ok"], **fields)))
    return [span for _, span in sorted(finished)]


def _scheduling(events):
    # Queue latency is per module. A blocked scheduler contributes wall time
    # once, irrespective of how many modules are waiting for that decision.
    wait, queue = Counter(), Counter()
    ready = {}
    running = set()
    blocked = None
    peak = 0
    active = None
    cpu, free = [], []
    for event in events:
        kind, t = event["kind"], event["t"]
        if kind in ("capacity", "dispatch", "run", "stop") and blocked:
            reason, since = blocked
            wait[reason] += t - since
            blocked = None
        if kind in ("run", "stop"):
            ready.clear()
            running.clear()
            active = None
        elif kind == "capacity":
            reason = event.get("reason")
            peak = max(peak, event.get("active", 0))
            active = event.get("active") if reason == "available" else None
            if event.get("queued") and reason and reason != "available":
                blocked = (reason, t)
            if "cpu_percent" in event:
                cpu.append(event["cpu_percent"])
            if "free_mib" in event:
                free.append(event["free_mib"])
        elif kind == "ready" and "module" in event:
            ready[event["module"]] = t
        elif kind == "dispatch" and "module" in event:
            name = event["module"]
            if name in ready:
                queue[name] += t - ready.pop(name)
            running.add(name)
            # A capacity sample counts submitted jobs, even if a completed
            # future has not been collected yet. Use the span fallback otherwise.
            peak = max(peak, active + 1 if active is not None else len(running))
            active = None
        elif kind == "module_end":
            running.discard(event.get("module"))
    return dict(wait_s=_seconds(wait), queue_s=_seconds(queue), peak_slots=peak,
                cpu_peak_percent=max(cpu, default=None), min_free_mib=min(free, default=None))


def analyze(events, limit: int) -> tuple[dict, dict]:
    """Analyze sanitized read_events output. Count failed turns that actually ran."""
    events = list(events)
    spans = _spans(events)
    roles = Counter()
    intervals = []
    for span in spans:
        if span["kind"] != "turn" or "role" not in span:
            continue
        role = span["role"]
        start, end = span["start_s"], span["end_s"]
        roles[role] += end - start
        if role in ("worker", "developer"):
            intervals.append((start, end, span.get("module", role)))
    metrics, segments = _sweep(intervals, limit)
    metrics["role_s"] = _seconds(roles)
    return metrics, {"spans": spans, "segments": segments, "scheduling": _scheduling(events)}
