from __future__ import annotations

import asyncio
import sys
import textwrap
from pathlib import Path

import pytest

from app.services.media.singleflight import SingleFlightGroup, SingleFlightReentryError


async def _wait_for_file(path: Path, task: asyncio.Task[str]) -> None:
    async with asyncio.timeout(10):
        while not path.exists():
            if task.done():
                await task
                raise AssertionError("shared process exited before readiness")
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_cancelling_one_subscriber_keeps_shared_work_for_other_subscriber():
    """Catches subscriber cancellation propagating into shared materialization."""
    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def materialize() -> str:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "media-path"

    first = asyncio.create_task(group.do("same", materialize))
    second = asyncio.create_task(group.do("same", materialize))
    await started.wait()
    while group.subscriber_count < 2:
        await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()

    assert await second == "media-path"
    assert calls == 1
    assert group.inflight_count == 0


@pytest.mark.asyncio
async def test_owner_cancel_does_not_kill_another_subscribers_shared_process(
    tmp_path: Path,
):
    from app.core import state
    from app.core.process import process_owner_scope, process_supervisor

    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    ready = tmp_path / "shared-ready"
    release = tmp_path / "shared-release"
    calls = 0
    baseline_processes = set(state.active_processes)

    async def materialize() -> str:
        nonlocal calls
        calls += 1
        result = await process_supervisor.run(
            [
                sys.executable,
                "-c",
                (
                    "import pathlib,time;"
                    f"ready=pathlib.Path({str(ready)!r});"
                    f"release=pathlib.Path({str(release)!r});"
                    "ready.touch();"
                    "\nwhile not release.exists(): time.sleep(0.01)"
                    "\nprint('shared-result')"
                ),
            ]
        )
        return result.stdout.decode().strip()

    async def subscribe(token: str) -> str:
        with process_owner_scope(token):
            return await group.do("shared-key", materialize)

    first = asyncio.create_task(subscribe("singleflight-first"))
    second = asyncio.create_task(subscribe("singleflight-second"))
    try:
        await _wait_for_file(ready, first)
        while group.subscriber_count < 2:
            await asyncio.sleep(0)

        await process_supervisor.cancel_owner("singleflight-first")
        with pytest.raises(asyncio.CancelledError):
            await first

        release.touch()
        assert await asyncio.wait_for(second, timeout=2) == "shared-result"
        assert calls == 1
        assert group.inflight_count == group.subscriber_count == 0
        assert process_supervisor.processes_for("singleflight-first") == ()
        assert set(state.active_processes) == baseline_processes
    finally:
        release.touch()
        for task in (first, second):
            if not task.done():
                task.cancel()
        await asyncio.gather(first, second, return_exceptions=True)


@pytest.mark.asyncio
async def test_last_owner_cancel_cleans_shared_factory_process(tmp_path: Path):
    from app.core import state
    from app.core.process import process_owner_scope, process_supervisor

    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    ready = tmp_path / "last-ready"
    partial = tmp_path / "last-output.part"
    baseline_processes = set(state.active_processes)

    async def materialize() -> str:
        await process_supervisor.run(
            [
                sys.executable,
                "-c",
                (
                    "import pathlib,time;"
                    f"pathlib.Path({str(partial)!r}).touch();"
                    f"pathlib.Path({str(ready)!r}).touch();"
                    "time.sleep(60)"
                ),
            ],
            cleanup_paths=(partial,),
        )
        return "unreachable"

    async def subscribe() -> str:
        with process_owner_scope("singleflight-last"):
            return await group.do("last-key", materialize)

    subscriber = asyncio.create_task(subscribe())
    try:
        await _wait_for_file(ready, subscriber)
        await process_supervisor.cancel_owner("singleflight-last")

        with pytest.raises(asyncio.CancelledError):
            await subscriber
        assert not partial.exists()
        assert group.inflight_count == group.subscriber_count == 0
        assert set(state.active_processes) == baseline_processes
    finally:
        if not subscriber.done():
            subscriber.cancel()
        await asyncio.gather(subscriber, return_exceptions=True)


@pytest.mark.asyncio
async def test_last_cancelled_subscriber_cleans_up_shared_work():
    """Catches abandoned work and inflight entries surviving the last subscriber."""
    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def materialize() -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return "unreachable"

    subscriber = asyncio.create_task(group.do("same", materialize))
    await started.wait()
    subscriber.cancel()

    with pytest.raises(asyncio.CancelledError):
        await subscriber
    await asyncio.wait_for(cancelled.wait(), timeout=1)
    assert group.inflight_count == 0
    assert group.subscriber_count == 0


@pytest.mark.asyncio
async def test_shared_exception_reaches_every_subscriber_and_does_not_leak_entry():
    """Catches a failed resolve being swallowed or poisoning the next request."""
    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    release = asyncio.Event()
    calls = 0

    async def resolve() -> str:
        nonlocal calls
        calls += 1
        await release.wait()
        raise RuntimeError("provider failed")

    first = asyncio.create_task(group.do("same", resolve))
    second = asyncio.create_task(group.do("same", resolve))
    while group.subscriber_count < 2:
        await asyncio.sleep(0)
    release.set()

    for subscriber in (first, second):
        with pytest.raises(RuntimeError, match="provider failed"):
            await subscriber
    assert calls == 1
    assert group.inflight_count == 0

    async def recover() -> str:
        return "fresh"

    assert await group.do("same", recover) == "fresh"


@pytest.mark.asyncio
async def test_distinct_keys_do_not_share_resolve_work():
    """Catches unrelated request keys receiving another request's result."""
    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    release = asyncio.Event()
    calls: list[str] = []

    async def work(value: str) -> str:
        calls.append(value)
        await release.wait()
        return value

    first = asyncio.create_task(group.do("one", lambda: work("first")))
    second = asyncio.create_task(group.do("two", lambda: work("second")))
    while group.subscriber_count < 2:
        await asyncio.sleep(0)
    release.set()

    assert await asyncio.gather(first, second) == ["first", "second"]
    assert sorted(calls) == ["first", "second"]
    assert group.inflight_count == 0


@pytest.mark.asyncio
async def test_same_group_same_key_factory_reentry_fails_fast_and_recovers():
    """Catches a shared factory awaiting itself and recursing during cancellation."""
    script = textwrap.dedent(
        """
        import asyncio
        import sys
        import app.core.process
        from app.services.media.singleflight import SingleFlightGroup

        async def main():
            group = SingleFlightGroup()

            async def reenter():
                return await asyncio.create_task(
                    group.do(
                        "same", lambda: asyncio.sleep(0, result="unreachable")
                    )
                )

            try:
                await group.do("same", reenter)
            except RuntimeError as error:
                assert "reentrant singleflight" in str(error).lower()
            else:
                raise AssertionError("same-key reentry was accepted")

            assert group.inflight_count == 0
            assert group.subscriber_count == 0
            assert await group.do(
                "same", lambda: asyncio.sleep(0, result="fresh")
            ) == "fresh"

        print("ready", flush=True)
        assert sys.stdin.readline().strip() == "start"
        asyncio.run(main())
        """
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        assert (
            await asyncio.wait_for(process.stdout.readline(), timeout=10)
        ).strip() == b"ready"
        stdout, stderr = await asyncio.wait_for(
            process.communicate(input=b"start\n"), timeout=5
        )
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()

    assert process.returncode == 0, (stdout + stderr).decode(errors="replace")


@pytest.mark.asyncio
async def test_nested_different_key_and_different_group_are_allowed():
    """Catches an over-broad reentry guard that rejects independent work."""
    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    other: SingleFlightGroup[str, str] = SingleFlightGroup()

    async def nested() -> str:
        different_key = await group.do(
            "different", lambda: asyncio.sleep(0, result="key")
        )
        different_group = await other.do(
            "same", lambda: asyncio.sleep(0, result="group")
        )
        return f"{different_key}-{different_group}"

    assert await group.do("same", nested) == "key-group"
    assert group.inflight_count == other.inflight_count == 0


@pytest.mark.asyncio
async def test_repeated_cancellation_cannot_interrupt_unsubscribe_cleanup():
    """Catches repeated cancel leaving a subscriber, flight, and factory behind."""
    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release = asyncio.Event()
    factory_stopped = asyncio.Event()

    async def work() -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            await release.wait()
            factory_stopped.set()
        return "unreachable"

    subscriber = asyncio.create_task(group.do("same", work))
    await started.wait()
    try:
        subscriber.cancel()
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)
        subscriber.cancel()
        await asyncio.sleep(0)
        subscriber.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(subscriber), timeout=1)
        await asyncio.wait_for(factory_stopped.wait(), timeout=1)
        assert group.inflight_count == 0
        assert group.subscriber_count == 0
    finally:
        release.set()
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_direct_same_key_factory_reentry_still_fails_fast():
    """Catches the lifetime-marker change weakening direct recursion rejection."""
    group: SingleFlightGroup[str, str] = SingleFlightGroup()

    async def reenter() -> str:
        return await group.do("same", lambda: asyncio.sleep(0, result="unreachable"))

    with pytest.raises(SingleFlightReentryError, match="reentrant singleflight"):
        await group.do("same", reenter)
    assert group.inflight_count == group.subscriber_count == 0


async def test_release_cannot_reenter_its_own_key():
    group: SingleFlightGroup[str, str] = SingleFlightGroup()

    async def work():
        return "ready"

    async def release(item):
        await asyncio.wait_for(group.do("same", work), timeout=1)

    with pytest.raises(SingleFlightReentryError):
        async with group.subscribe("same", work, release=release) as result:
            assert await result == "ready"
    assert await group.do("same", work) == "ready"


async def test_cancel_at_factory_return_releases_unclaimed_result():
    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    released = []

    async def work():
        subscriber.cancel()
        return "ready"

    async def release(item):
        released.append(item)

    async def consume():
        async with group.subscribe("same", work, release=release) as result:
            await result
            pytest.fail("cancelled subscriber received the result")

    subscriber = asyncio.create_task(consume())
    with pytest.raises(asyncio.CancelledError):
        await subscriber
    assert released == ["ready"]
    assert group.inflight_count == 0


@pytest.mark.asyncio
async def test_detached_child_can_reuse_key_after_factory_success():
    """Catches an inherited factory marker rejecting work after its flight ended."""
    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    release_child = asyncio.Event()
    child_holder: list[asyncio.Task[str]] = []

    async def delayed_child() -> str:
        await release_child.wait()
        return await group.do("same", lambda: asyncio.sleep(0, result="later"))

    async def factory() -> str:
        child_holder.append(asyncio.create_task(delayed_child()))
        return "outer"

    assert await group.do("same", factory) == "outer"
    assert group.inflight_count == group.subscriber_count == 0
    release_child.set()

    assert await asyncio.wait_for(child_holder[0], timeout=1) == "later"
    assert group.inflight_count == group.subscriber_count == 0


@pytest.mark.asyncio
async def test_detached_child_can_reuse_key_after_factory_failure():
    """Catches a failed factory leaving an active marker in inherited context."""
    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    release_child = asyncio.Event()
    child_holder: list[asyncio.Task[str]] = []

    async def delayed_child() -> str:
        await release_child.wait()
        return await group.do("same", lambda: asyncio.sleep(0, result="later"))

    async def factory() -> str:
        child_holder.append(asyncio.create_task(delayed_child()))
        raise RuntimeError("factory failed")

    with pytest.raises(RuntimeError, match="factory failed"):
        await group.do("same", factory)
    assert group.inflight_count == group.subscriber_count == 0
    release_child.set()

    assert await asyncio.wait_for(child_holder[0], timeout=1) == "later"
    assert group.inflight_count == group.subscriber_count == 0


@pytest.mark.asyncio
async def test_detached_child_can_reuse_key_after_factory_cancellation():
    """Catches cancellation leaving an inherited factory marker permanently active."""
    group: SingleFlightGroup[str, str] = SingleFlightGroup()
    factory_started = asyncio.Event()
    release_child = asyncio.Event()
    child_holder: list[asyncio.Task[str]] = []

    async def delayed_child() -> str:
        await release_child.wait()
        return await group.do("same", lambda: asyncio.sleep(0, result="later"))

    async def factory() -> str:
        child_holder.append(asyncio.create_task(delayed_child()))
        factory_started.set()
        await asyncio.Event().wait()
        return "unreachable"

    subscriber = asyncio.create_task(group.do("same", factory))
    await factory_started.wait()
    subscriber.cancel()
    with pytest.raises(asyncio.CancelledError):
        await subscriber
    assert group.inflight_count == group.subscriber_count == 0
    release_child.set()

    assert await asyncio.wait_for(child_holder[0], timeout=1) == "later"
    assert group.inflight_count == group.subscriber_count == 0
