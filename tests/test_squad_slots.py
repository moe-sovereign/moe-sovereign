import asyncio

import pytest

from services.squad.slots import SlotPool, get_pool


@pytest.mark.asyncio
async def test_never_more_concurrent_than_slots_and_no_double_assignment():
    pool = SlotPool(["e1", "e2", "e3"])
    active: set[str] = set()
    peak = 0
    seen: list[str] = []

    async def worker() -> None:
        nonlocal peak
        async with pool.slot() as ep:
            assert ep not in active
            active.add(ep)
            seen.append(ep)
            peak = max(peak, len(active))
            await asyncio.sleep(0.01)
            active.discard(ep)

    await asyncio.gather(*[worker() for _ in range(8)])
    assert peak == 3
    assert len(seen) == 8
    assert pool.free_count == 3


@pytest.mark.asyncio
async def test_released_after_exception():
    pool = SlotPool(["e1"])
    with pytest.raises(RuntimeError):
        async with pool.slot():
            raise RuntimeError("boom")
    assert pool.free_count == 1


@pytest.mark.asyncio
async def test_released_after_cancel():
    pool = SlotPool(["e1"])
    started = asyncio.Event()

    async def hold() -> None:
        async with pool.slot():
            started.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(hold())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pool.free_count == 1
    async with asyncio.timeout(1):
        async with pool.slot() as ep:
            assert ep == "e1"


@pytest.mark.asyncio
async def test_waiter_gets_slot_when_freed():
    pool = SlotPool(["e1"])
    order: list[str] = []

    async def first() -> None:
        async with pool.slot():
            order.append("first")
            await asyncio.sleep(0.02)

    async def second() -> None:
        await asyncio.sleep(0.005)
        async with pool.slot():
            order.append("second")

    await asyncio.gather(first(), second())
    assert order == ["first", "second"]


def test_pool_requires_endpoints_and_is_cached_by_sorted_names():
    with pytest.raises(ValueError):
        SlotPool([])
    assert get_pool(["b", "a"]) is get_pool(["a", "b"])


@pytest.mark.asyncio
async def test_preferred_endpoint_is_taken_when_free_else_any():
    pool = SlotPool(["e1", "e2", "e3"])
    async with pool.slot(prefer="e3") as ep:
        assert ep == "e3"
        async with pool.slot(prefer="e3") as other:
            assert other == "e1"  # preferred is busy, first free is used
    assert pool.free_count == 3
    async with pool.slot(prefer="unknown") as ep:
        assert ep == "e1"
