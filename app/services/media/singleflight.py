"""Cancellation-safe in-process coalescing for identical async work."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Hashable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from app.core.asyncio_utils import await_owned


@dataclass(eq=False, slots=True)
class _FactoryOwner:
    """Opaque process owner for one shared factory, independent of subscribers."""

    group_id: int
    key: Hashable
    active: bool = True


_ACTIVE_FACTORIES: ContextVar[tuple[_FactoryOwner, ...]] = ContextVar(
    "singleflight_active_factories", default=()
)


@dataclass(slots=True)
class _Flight[T]:
    task: asyncio.Task[T]
    release: Callable[[T], Awaitable[None]] | None
    subscribers: int = 0
    retired: asyncio.Event = field(default_factory=asyncio.Event)

    async def close(self) -> None:
        if not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if (
            not self.task.cancelled()
            and self.task.exception() is None
            and self.release is not None
        ):
            await self.release(self.task.result())


class SingleFlightReentryError(RuntimeError):
    """A shared factory tried to subscribe to its own group/key flight."""


class SingleFlightGroup[K: Hashable, T]:
    """Share one task per key without sharing subscriber cancellation."""

    def __init__(self) -> None:
        self._flights: dict[K, _Flight[T]] = {}

    @property
    def inflight_count(self) -> int:
        return len(self._flights)

    @property
    def subscriber_count(self) -> int:
        return sum(flight.subscribers for flight in self._flights.values())

    async def do(self, key: K, work: Callable[[], Awaitable[T]]) -> T:
        async with self.subscribe(key, work) as result:
            return await result

    @asynccontextmanager
    async def subscribe(
        self,
        key: K,
        work: Callable[[], Awaitable[T]],
        *,
        release: Callable[[T], Awaitable[None]] | None = None,
    ) -> AsyncIterator[asyncio.Future[T]]:
        """Hold one shielded result per event loop key through the last subscriber.

        The first caller supplies both work and release. A zero subscriber count
        means cleanup owns the key until the old factory and its result settle.
        """
        if any(
            owner.active and owner.group_id == id(self) and owner.key == key
            for owner in _ACTIVE_FACTORIES.get()
        ):
            raise SingleFlightReentryError(
                "reentrant singleflight call for the active group and key"
            )
        while (flight := self._flights.get(key)) is not None and not flight.subscribers:
            await flight.retired.wait()
        if flight is None:
            flight = _Flight(asyncio.create_task(self._invoke(key, work)), release)
            self._flights[key] = flight
        elif flight.task is asyncio.current_task():
            raise SingleFlightReentryError(
                "reentrant singleflight call for the active group and key"
            )
        flight.subscribers += 1
        try:
            yield asyncio.shield(flight.task)
        finally:
            flight.subscribers -= 1
            if flight.subscribers == 0:
                try:
                    if not flight.task.done() or flight.release is not None:
                        await await_owned(self._invoke(key, flight.close))
                    elif not flight.task.cancelled():
                        flight.task.exception()
                finally:
                    del self._flights[key]
                    flight.retired.set()

    async def _invoke[U](self, key: K, work: Callable[[], Awaitable[U]]) -> U:
        from app.core.process import process_owner_scope

        owner = _FactoryOwner(id(self), key)
        inherited = tuple(item for item in _ACTIVE_FACTORIES.get() if item.active)
        token = _ACTIVE_FACTORIES.set((*inherited, owner))
        try:
            with process_owner_scope(owner):
                return await work()
        finally:
            owner.active = False
            _ACTIVE_FACTORIES.reset(token)
