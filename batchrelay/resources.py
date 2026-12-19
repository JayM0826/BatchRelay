"""Admission limits for an explicitly configured module pool.

The coordinator owns the turn ledger. A turn counts one Codex call and makes
no prediction about account quotas or fees. Host measurements are soft limits
for new work only. A single job can still run under pressure or on an unknown
host. Existing jobs always keep their slots until they finish.
"""
import ctypes
from functools import lru_cache
import os
import sys
import time


# default, minimum, maximum. Zero disables the respective probe.
_LIMITS = {
    "max_agents": (4, 1, 8),
    "max_turns": (64, 1, 256),
    "max_revisions": (0, 0, 3),
    "prioritize": (0, 0, 1),
    "dynamic": (0, 0, 1),
    "cpu_limit_percent": (90, 0, 100),
    "memory_per_weight_mib": (256, 0, 65536),
    "reserve_memory_mib": (512, 0, 1048576),
}


def policy(pool: dict) -> dict:
    """Validate and expand the trusted plan's pool object without mutating it."""
    if type(pool) is not dict or pool.keys() - _LIMITS.keys():
        raise RuntimeError("Unsupported module pool configuration")
    result = {}
    for name, (default, low, high) in _LIMITS.items():
        # Absent means FIFO with wave barriers. Keep older normalized records unchanged.
        if name in ("prioritize", "dynamic") and name not in pool:
            continue
        value = pool.get(name, default)
        if type(value) is not int or not low <= value <= high:
            raise RuntimeError(f"Invalid pool.{name} (integer {low}..{high})")
        result[name] = value
    return result


def _cpu_times() -> tuple[int, int]:
    """Read cumulative idle and total ticks across all logical processors."""
    if os.name == "nt":
        idle, kernel, user = (ctypes.c_uint64() for _ in range(3))
        if not ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            raise OSError("GetSystemTimes failed")
        # Windows includes idle time in the kernel count.
        return idle.value, kernel.value + user.value
    if sys.platform.startswith("linux"):
        with open("/proc/stat", encoding="ascii") as stat:
            fields = stat.readline().split()
        if len(fields) >= 5 and fields[0] == "cpu":
            # Guest times are already included in the user and nice counters.
            ticks = [int(x) for x in fields[1:9]]
            return sum(ticks[3:5]), sum(ticks)
    raise OSError("CPU statistics unavailable")


@lru_cache(maxsize=1)
def _load_percent(second: int) -> float:
    # One short sample per scheduling second, shared by all admissions.
    idle, total = _cpu_times()
    time.sleep(.1)
    next_idle, next_total = _cpu_times()
    elapsed = next_total - total
    if elapsed <= 0 or not 0 <= next_idle - idle <= elapsed:
        raise OSError("CPU counters unavailable")
    return 100 * (elapsed - (next_idle - idle)) / elapsed


def _free_mib() -> int:
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                        ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                        ("remaining_fields", ctypes.c_uint64 * 5)]

        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise OSError("GlobalMemoryStatusEx failed")
        return status.available // (1024 * 1024)
    if sys.platform.startswith("linux"):
        with open("/proc/meminfo", encoding="ascii") as info:
            for line in info:
                if line.startswith("MemAvailable:"):
                    _, value, unit = line.split()
                    if unit == "kB":
                        return int(value) // 1024
    raise OSError("Memory statistics unavailable")


def _capacity(pool: dict, sample: dict | None = None) -> int:
    # Capture the readings used by this exact decision. Never probe again for
    # telemetry, or report disabled and unavailable sensors as zero.
    if sample is None:
        sample = {}
    slots = pool["max_agents"]
    try:
        if pool["cpu_limit_percent"]:
            cpus = (len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity")
                    else os.cpu_count())
            if (cpus or 1) < slots:
                slots = cpus or 1
                sample["reason"] = "cpu" if cpus else "probe"
            if slots > 1:
                sample["cpu_percent"] = _load_percent(int(time.monotonic()))
                if sample["cpu_percent"] >= pool["cpu_limit_percent"]:
                    sample["reason"] = "cpu"
                    return 1
        unit = pool["memory_per_weight_mib"]
        if unit and slots > 1:
            # Reserve potential peak growth for *all* running jobs, including
            # launches whose process memory has not yet appeared in the OS.
            sample["free_mib"] = _free_mib()
            memory_slots = (sample["free_mib"] - pool["reserve_memory_mib"]) // unit
            if memory_slots < slots:
                sample["reason"] = "memory"
                slots = memory_slots
    except (OSError, ValueError, AttributeError):
        sample["reason"] = "probe"
        return 1
    return max(1, slots)


def available(pool: dict, active: list[int], remaining_turns: int, reserve_turns: int,
              *, sample: dict | None = None) -> int:
    """Return free weight units for the next job, or zero without a usable turn.

    Each dispatch costs one call regardless of weight. The caller must charge
    it and recheck before the next dispatch. When idle and the result is
    positive, one overweight job may run alone. The optional sample receives
    the reason for waiting and any host measurements used for this decision.
    """
    limits = policy(pool)
    if (type(active) is not list or
            any(type(w) is not int or not 1 <= w <= 8 for w in active)):
        raise RuntimeError("Invalid active module weights")
    if any(type(n) is not int or n < 0 for n in (remaining_turns, reserve_turns)):
        raise RuntimeError("Invalid remaining or reserved turn count")
    calls = min(remaining_turns, limits["max_turns"]) - reserve_turns
    used = sum(active)
    if sample is not None:
        sample.clear()
    if calls <= 0 or used >= limits["max_agents"]:
        if sample is not None:
            sample["reason"] = ("budget" if calls <= 0 else
                                "pool" if len(active) >= limits["max_agents"] else "weight")
        return 0
    slots = _capacity(limits) if sample is None else _capacity(limits, sample)
    if sample is not None:
        if slots > used:
            sample["reason"] = "available"
        else:
            sample.setdefault("reason", "weight")
    return max(0, slots - used)
