"""Slot pool: hands each concurrent worker its own free endpoint.

The pool is process-wide and only valid while ``langgraph-app`` runs a single
worker process; a second process would not see the reservations of the first.
Reservation and release go through one ``asyncio.Condition`` so an endpoint is
never given to two workers at once, and the release in ``finally`` also covers
exceptions and task cancellation.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator, Sequence


class SlotPool:
    """A fixed set of endpoint names, each usable by one worker at a time."""

    def __init__(self, endpoints: Sequence[str]) -> None:
        names = list(dict.fromkeys(str(e) for e in endpoints if str(e)))
        if not names:
            raise ValueError("SlotPool needs at least one endpoint")
        self._all = names
        self._free = list(names)
        self._cond = asyncio.Condition()

    @property
    def size(self) -> int:
        return len(self._all)

    @property
    def free_count(self) -> int:
        return len(self._free)

    @asynccontextmanager
    async def slot(self, prefer: str | None = None) -> AsyncIterator[str]:
        """Reserve a free endpoint; ``prefer`` is taken when free (its model is already warm)."""
        async with self._cond:
            while not self._free:
                await self._cond.wait()
            if prefer is not None and prefer in self._free:
                self._free.remove(prefer)
                endpoint = prefer
            else:
                endpoint = self._free.pop(0)
        try:
            yield endpoint
        finally:
            # shield: the release must complete even when the task is cancelled
            await asyncio.shield(self._release(endpoint))

    async def _release(self, endpoint: str) -> None:
        async with self._cond:
            self._free.append(endpoint)
            # keep the configured order so the first endpoints (and their loaded models) are used first
            self._free.sort(key=self._all.index)
            self._cond.notify()


_POOLS: dict[tuple[str, ...], SlotPool] = {}


def get_pool(endpoints: Sequence[str]) -> SlotPool:
    """Process-wide pool for a set of endpoints, keyed by the sorted names."""
    key = tuple(sorted(dict.fromkeys(str(e) for e in endpoints if str(e))))
    pool = _POOLS.get(key)
    if pool is None:
        pool = SlotPool(key)
        _POOLS[key] = pool
    return pool
