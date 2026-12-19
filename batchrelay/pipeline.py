"""Bounded look-ahead. Only the foreground coordinator owns GitHub and integration."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import json
from threading import Event, Lock
import time
import uuid

from .capacity import Capacity, NoBackgroundCapacity
from .config import min_turns, require
from .context import Context
from .events import Recorder
from .isolation import module_repo
from .pipeline_graph import eligible
from .state import Journal


def active(engine):
    ahead = getattr(engine, "pipeline", None)
    return ahead if isinstance(ahead, Pipeline) else None


def slot(engine, check, weight=1):
    ahead = active(engine)
    return ahead.capacity.slot(weight, check) if ahead else nullcontext()


@contextmanager
def campaign(engine, through):
    if "pipeline" not in engine.p:
        yield None
        return
    ahead = Pipeline(engine, through)
    engine.pipeline = ahead
    try:
        yield ahead
    finally:
        ahead.cancel.set()
        ahead.executor.shutdown(wait=True, cancel_futures=True)
        engine.pipeline = None


def _duration(intervals, cutoff):
    total = end = 0
    for a, b in sorted(intervals):
        total += max(0, min(cutoff, b) - max(a, end))
        end = max(end, b)
    return total


class _Deferred(RuntimeError):
    """Intake caught up with work still waiting for spare capacity."""


class Pipeline:
    def __init__(self, engine, through):
        self.engine, self.through = engine, through
        self.plan, self.root = engine.p, engine.root
        pool = self.plan["pool"]
        self.capacity = Capacity(pool)
        self.executor = ThreadPoolExecutor(max_workers=pool["max_agents"], thread_name_prefix="ahead")
        self.cancel = Event()
        self.pending = {}
        self.results = {}
        self.accounting = Lock()
        self.prior_peak = 0

    @property
    def peak(self):
        return max(self.prior_peak, self.capacity.peak)

    def observe(self, j):
        value = j.data["pipeline"]["peak_slots"]
        require(type(value) is int and 0 <= value <= self.plan["pool"]["max_agents"],
                "Invalid pipeline peak")
        self.prior_peak = max(self.prior_peak, value)

    def credit(self, n):
        return sum(target == n for target, _ in self.results)

    def _journal(self, n, name):
        return Journal(self.root, f"early-{n}-{name}")

    def _ledger(self, n, now):
        """Rebuild paid turns and the union of active wall time for one target."""
        entries, intervals = {}, []
        for module in self.plan["tasks"][n - self.plan["first"]]["modules"]:
            draft = self._journal(n, module["id"])
            if not draft.dir.exists():
                continue
            d = draft.data
            require(d.get("plan") == self.plan["digest"] and d.get("target_batch") == n
                    and d.get("batch") == draft.n and type(d.get("turns")) is int
                    and 0 <= d["turns"] <= 1, "Unverified early work ledger")
            start, end = d.get("started"), d.get("finished", now)
            require(type(start) in (float, int) and type(end) in (float, int)
                    and 0 < start <= end <= now, "Invalid early work timing")
            intervals.append((start, end))
            entries[module["id"]] = draft
        return entries, intervals

    def _claim(self, draft, job):
        # Overlapping workers share a deadline. Time between waves is free.
        with self.accounting:
            now = time.time()
            _, intervals = self._ledger(job["batch"], now)
            remaining = self.plan["minutes"] * 60 - _duration(intervals, now)
            require(remaining > 0, "Early work exhausted batch time")
            draft.claim(plan=self.plan["digest"], target_batch=job["batch"], base=job["base"],
                        deadline=now + remaining, turns=0)

    def start(self, j, repo, limit):
        """Snapshot once at a verified base. Workers never read a moving feature tip."""
        self.capacity.set_limit(limit)
        todo = []
        for n, module in eligible(self.plan, j.n, self.through):
            name = module["id"]
            if module.get("weight", 1) >= limit or (self.root / str(n)).exists():
                continue
            draft = self._journal(n, name)
            if (n, name) not in self.pending and not draft.dir.exists():
                todo.append((n, module, draft))
        if not todo:
            return
        j.check()
        # Snapshot uses a separate Git branch namespace from all worker names.
        marker = next(f"snapshot{i}" for i in range(len(todo) + 1)
                      if all(m["id"] != f"snapshot{i}" for _, m, _ in todo))
        source = module_repo(repo, j.dir / ("pin-" + uuid.uuid4().hex[:8]), marker, j.data["base"])
        for n, module, draft in todo:
            j.check()
            task = self.plan["tasks"][n - self.plan["first"]]
            brief = {"provisional": True, "foreground_batch": j.n, "agent_limit": limit,
                     "constraints": "Isolated draft only. No future handover or permission is implied."}
            assignment = self.engine.assignment(j, task, brief, target=n)
            caught_up = Event()
            future = self.executor.submit(self._prepare, source, module, assignment, draft, caught_up)
            self.pending[n, module["id"]] = (future, caught_up)
        stats = j.data["pipeline"]
        j.update(pipeline=stats | {"started": stats["started"] + len(todo)})

    def _prepare(self, source, module, assignment, draft, caught_up):
        from .modules import _worker

        def waiting():
            draft.check()
            require(not self.cancel.is_set(), "Pipeline cancelled")
            if caught_up.is_set():
                raise _Deferred

        try:
            with self.capacity.slot(module.get("weight", 1), waiting, early=True):
                job = json.loads(assignment)
                self._claim(draft, job)
                store = Context(draft.dir / "context")
                draft.metrics = Recorder(draft.dir / "metrics")
                draft.update(assignment_ref=store.put("assignment", job))
                work = draft.dir / "modules"
                work.mkdir()
                try:
                    child, _, evidence = _worker(
                        self.engine, draft, source, store, module, job["base"], (), self.cancel,
                        wave=1, directory=work, inputs={})
                    receipt = store.put("result", evidence)
                    with self.accounting:
                        draft.mark("checked", finished=time.time(), receipt=receipt)
                    return source, child, evidence
                except BaseException:
                    with self.accounting:
                        draft.mark("failed", finished=time.time())
                    raise
        except (_Deferred, NoBackgroundCapacity):
            require(not draft.data, "Cannot defer a started module")
            return None

    def intake(self, n):
        """Only live results are reusable. Charge prior attempts even after process loss."""
        task = self.plan["tasks"][n - self.plan["first"]]
        for (target, _), (_, caught_up) in self.pending.items():
            if target == n:
                caught_up.set()
        for module in task["modules"]:
            name = module["id"]
            future = self.pending.pop((n, name), None)
            if future:
                result = future[0].result()
                if result is not None:
                    self.results[n, name] = result
        entries, intervals = self._ledger(n, time.time())
        turns = sum(item.data["turns"] for item in entries.values())
        adopted = [name for target, name in self.results if target == n]
        for name in adopted:
            require(name in entries, "Lost pipeline journal")
            draft = entries[name]
            d = draft.data
            evidence = self.results[n, name][2]
            require(d["phase"] == "checked" and d["turns"] == 1
                    and Context(draft.dir / "context").get("result", d["receipt"]) == evidence,
                    "Pipeline result does not match its ledger")
        need = min_turns(task, paos=self.engine.is_paos) + turns - len(adopted)
        require(need <= self.plan["pool"]["max_turns"], "Insufficient budget after early work")
        spent = _duration(intervals, time.time())
        require(spent < self.plan["minutes"] * 60, "Early work exhausted batch time")
        cutoff = Journal(self.root, n - 1).data["history"][-1][1] if intervals else 0
        stats = dict(early_turns=turns, early_s=round(spent, 6), started=0, adopted=[],
                     overlap_s=round(_duration(intervals, cutoff), 6), peak_slots=self.peak)
        return dict(turns=turns, spent_s=spent, pipeline=stats)

    def take(self, n, modules):
        """Consume at most once. Rebuilding a failed draft never reuses old output."""
        return {name: self.results.pop((n, name)) for name in modules if (n, name) in self.results}
