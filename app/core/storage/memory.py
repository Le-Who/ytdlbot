from collections.abc import Callable
from time import monotonic
from typing import Any

from cachetools import TLRUCache

from .base import StateStorage


class MemoryStorage(StateStorage):
    def __init__(
        self, maxsize: int, ttl: int, *, clock: Callable[[], float] = monotonic
    ):
        self.default_ttl = ttl
        self._cache: TLRUCache[str, tuple[Any, int], float] = TLRUCache(
            maxsize=maxsize, ttu=lambda key, entry, now: now + entry[1], timer=clock
        )

    async def get(self, key: str, type_hint: Any = None) -> Any:
        entry = self._cache.get(key)
        return entry[0] if entry is not None else None

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        self._cache[key] = value, ttl or self.default_ttl

    async def delete(self, key: str) -> None:
        self._cache.pop(key, None)

    async def clear(self) -> None:
        self._cache.clear()
