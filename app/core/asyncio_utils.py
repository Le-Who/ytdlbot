"""Settle owned asynchronous work before releasing its resources."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import BinaryIO


async def await_owned[T](operation: Awaitable[T]) -> T:
    """Join an owned operation across cancellation, then restore cancellation.

    In particular, cancelling an asyncio wrapper cannot stop its disk worker
    thread. The caller must retain handles and paths until that worker settles.
    """
    task: asyncio.Future[T] = asyncio.ensure_future(operation)
    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            if cancellation is None:
                cancellation = error
        except BaseException:
            if cancellation is None:
                raise
            break
    if cancellation is not None:
        if not task.cancelled():
            task.exception()
        raise cancellation
    return task.result()


class BufferedDiskWriter:
    def __init__(self, output: BinaryIO, limit: int) -> None:
        self._output = output
        self._limit = limit
        self._pending = bytearray()
        self._chunks = 0

    async def write(self, chunk: bytes) -> None:
        if len(self._pending) + len(chunk) > self._limit:
            await self.flush()
        if len(chunk) >= self._limit:
            await await_owned(asyncio.to_thread(self._output.write, chunk))
        else:
            self._pending.extend(chunk)
            self._chunks += 1
            if self._chunks >= 128 or len(self._pending) == self._limit:
                await self.flush()

    async def flush(self) -> None:
        if self._pending:
            await await_owned(asyncio.to_thread(self._output.write, self._pending))
            self._pending = bytearray()
            self._chunks = 0
