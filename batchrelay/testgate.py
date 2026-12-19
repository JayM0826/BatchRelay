"""Local tests run serially unless the trusted plan identifies independent checks."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from itertools import groupby
from threading import Event, Lock

from . import checks, pipeline
from .config import require


def _indices(values):
    require(type(values) is list and all(type(i) is int and i > 0 for i in values)
            and len(set(values)) == len(values), "Expected unique positive test indices")
    return sorted(values)


def validate_policy(value: dict) -> dict:
    """Normalize optional test settings without changing the supplied plan."""
    require(type(value) is dict and not value.keys() - {"workers", "parallel_groups", "early", "read_only"},
            "Unsupported test policy")
    workers = value.get("workers", 1)
    require(type(workers) is int and 1 <= workers <= 8, "Expected 1 to 8 test workers")
    groups = value.get("parallel_groups", [])
    require(type(groups) is list, "Expected parallel test groups")
    groups = [_indices(group) for group in groups]
    seen = set()
    for group in groups:
        require(len(group) >= 2 and seen.isdisjoint(group),
                "Parallel test groups must be disjoint and contain at least two tests")
        seen.update(group)
    result = dict(workers=workers, parallel_groups=groups, early=_indices(value.get("early", [])))
    if "read_only" in value:
        result["read_only"] = _indices(value["read_only"])
    return result


def validate_groups(policy: dict, count: int) -> dict:
    """Validate against the complete command list for each individual batch."""
    settings = validate_policy(policy)
    require(type(count) is int and count > 0, "Missing candidate tests")
    for ids in [*settings["parallel_groups"], settings["early"], settings.get("read_only", [])]:
        require(not ids or ids[-1] <= count, "Test index outside candidate suite")
    return settings


class _SiblingFailed(RuntimeError):
    pass


def _parallel(ids, workers, run, cancelled):
    """Bound outstanding work and interrupt other sandboxes on the first error."""
    pending = iter(ids)
    claim = Lock()

    def consume():
        while not cancelled.is_set():
            with claim:
                index = next(pending, None)
            if index is None:
                return
            try:
                run(index)
            except _SiblingFailed:
                return  # The failing future will propagate its original error.
            except BaseException:
                cancelled.set()
                raise

    with ThreadPoolExecutor(max_workers=workers) as threads:
        try:
            futures = [threads.submit(consume) for _ in range(min(workers, len(ids)))]
            for future in as_completed(futures):
                future.result()
        except BaseException:
            cancelled.set()
            raise


def run_groups(engine, j, repo, commands, *, scope="candidate", attempt=1,
               indices=None, head=None) -> list[int]:
    """Execute eligible checks on a clean revision, preserving original 1-based IDs.

    Early results never count toward candidate acceptance. Unlisted checks and
    transitions between groups are barriers in the selected command order.
    """
    policy = validate_groups(engine.p.get("test_policy", {}), len(commands))
    require(scope in ("candidate", "early") and type(attempt) is int and attempt > 0,
            "Invalid test scope or attempt")
    full = list(range(1, len(commands) + 1))
    selected = full if scope == "candidate" else policy["early"]
    if indices is not None:
        indices = _indices(indices)
        if scope == "candidate":
            require(indices == full, "Candidate tests must cover the full suite")
        elif extra := set(indices) - set(selected):
            tasks = engine.p.get("tasks", [])
            batch = j.n - engine.p["first"] if "first" in engine.p else -1
            require(0 <= batch < len(tasks), "Missing trusted task for early checks")
            accepted = [cmd for module in tasks[batch].get("modules", [])
                        for cmd in module.get("acceptance", [])]
            require(all(i <= len(commands) and commands[i - 1] in accepted for i in extra),
                    "Only authorized early checks can run as a subset")
        selected = indices
    if not selected:
        return []
    if head is None:
        head = j.data["head"]
    if scope == "candidate":
        require(head == j.data["head"], "Candidate test revision mismatch")
    limit = j.data.get("pool_limit", 1 if engine.p.get("adapter") == "paos" else 8)
    workers = min(policy["workers"], engine.p.get("pool", {}).get("max_agents", 8), limit)
    require(type(workers) is int and 1 <= workers <= 8, "Invalid test concurrency limit")
    groups = {i: n for n, ids in enumerate(policy["parallel_groups"]) for i in ids}
    read_only = set(policy.get("read_only", []))
    if checks._WINDOWS and engine.test is checks.run_test:
        # Split the native schedule before timing test spans. Never count threads
        # waiting for the same private-scratch slot as executing in parallel.
        groups = {i: group for i, group in groups.items() if i in read_only}
    cancelled = Event()
    audit = Lock()
    passed = []
    recorder = getattr(j, "metrics", None)

    def check():
        if cancelled.is_set():
            raise _SiblingFailed("Another local test failed")
        j.check()

    def run(i):
        check()
        print(f"#{j.n} sandbox test {i}/{len(commands)}", flush=True)
        span = (recorder.span("test", scope=scope, group=i, attempt=attempt)
                if recorder is not None else nullcontext())
        with pipeline.slot(engine, check), span:
            # run_test creates one private scratch directory per call. Git
            # checks can update the index and must never race one another.
            options = {"read_only": True} if i in read_only else {}
            engine.test(engine.exe, repo.path, commands[i - 1], check, engine.p["test_seconds"],
                        **options)
            with audit:
                repo.assert_clean(head)
                check()
                passed.append(i)

    check()
    repo.assert_clean(head)
    try:
        for group, members in groupby(selected, key=groups.get):
            ids = list(members)
            if group is None or workers == 1 or len(ids) == 1:
                for i in ids:
                    run(i)
            else:
                _parallel(ids, workers, run, cancelled)
        passed.sort()
        require(passed == selected, "Incomplete local test execution")
    except BaseException:
        # All in-flight tests have exited before the final integrity check.
        repo.assert_clean(head)
        raise
    return passed
