"""Shared weighted admission for foreground and speculative batch work."""
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import Condition

from . import resources


class NoBackgroundCapacity(RuntimeError):
    """The current batch no longer permits this weight to speculate."""


class Capacity:
    """Prioritize foreground work, with FIFO ordering within each class.

    No preemption: a lower limit only affects future admissions. The caller
    owns turn accounting and cancellation, including while waiting.
    """

    def __init__(self, pool: dict):
        self._pool = resources.policy(pool)
        self._limit = self._pool["max_agents"]
        self._condition = Condition()
        self._foreground = deque()
        self._background = deque()
        self._active = {}
        self._peak = 0

    @property
    def peak(self) -> int:
        """Maximum concurrent holders, not the sum of their weights."""
        with self._condition:
            return self._peak

    def set_limit(self, limit: int) -> None:
        """Apply an effective batch limit without exceeding the trusted plan."""
        if type(limit) is not int or not 1 <= limit <= 8:
            raise RuntimeError("Invalid effective agent limit")
        with self._condition:
            self._limit = min(limit, self._pool["max_agents"])
            self._condition.notify_all()

    def _eligible(self, ticket, weight, early):
        if early and weight >= self._limit:
            # A lower adapter limit may invalidate an already queued request.
            raise NoBackgroundCapacity("Early work cannot reserve a foreground slot")
        if (self._foreground or self._background)[0] is not ticket:
            return False
        # A running foreground job already occupies the reserved unit. Do not
        # leave a second unit idle when a background job can fit beside it.
        if early and sum(w for w, bg in self._active.values() if bg) + weight >= self._limit:
            return False
        active = [w for w, _ in self._active.values()]
        # A single placeholder turn asks for host capacity only. The external
        # ledger is charged once by the caller, never by this gate or its polls.
        pool = self._pool | {"max_agents": self._limit}
        free = resources.available(pool, active, remaining_turns=1, reserve_turns=0)
        return weight <= free or (not early and not active and free > 0)

    @contextmanager
    def slot(self, weight: int, check: Callable[[], None], *, early: bool = False) -> Iterator[None]:
        """Hold one slot until exit. A cancelled request never keeps its place."""
        if type(weight) is not int or not 1 <= weight <= 8 or type(early) is not bool:
            raise RuntimeError("Invalid slot request")
        ticket = object()
        queue = self._background if early else self._foreground
        with self._condition:
            queue.append(ticket)
        try:
            while True:
                check()  # Never run caller code under the admission lock.
                with self._condition:
                    if self._eligible(ticket, weight, early):
                        self._active[ticket] = (weight, early)
                        queue.popleft()
                        self._peak = max(self._peak, len(self._active))
                        self._condition.notify_all()
                        break
                    self._condition.wait(timeout=0.1)
            check()  # A host probe can outlast the caller's deadline.
            yield
        finally:
            with self._condition:
                if self._active.pop(ticket, None) is None:
                    queue.remove(ticket)
                self._condition.notify_all()
