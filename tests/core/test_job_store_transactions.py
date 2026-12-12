from __future__ import annotations

import asyncio
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from app.core.job_store import DeliveryOutcome, JobState, JobStore


class ObservedConnection(sqlite3.Connection):
    closed = False
    fail_commit = False

    def commit(self) -> None:
        if self.fail_commit:
            raise sqlite3.OperationalError("synthetic disk full during commit")
        super().commit()

    def close(self) -> None:
        self.closed = True
        super().close()


def observe_connections(monkeypatch, store: JobStore, *, fail_commit=False):
    connections: list[ObservedConnection] = []

    def connect() -> ObservedConnection:
        connection = sqlite3.connect(
            store.path,
            timeout=store.busy_timeout_ms / 1000,
            isolation_level=None,
            check_same_thread=False,
            factory=ObservedConnection,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.fail_commit = fail_commit
        connections.append(connection)
        return connection

    monkeypatch.setattr(store, "_connect", connect)
    return connections


async def running_job(path: Path) -> JobStore:
    store = JobStore(path)
    await store.accept_update({"update_id": 701})
    assert await store.acquire_worker("worker", lease_seconds=60)
    assert await store.claim_next("worker", lease_seconds=60) is not None
    return store


@pytest.mark.parametrize("operation", ["reserve", "renew", "complete", "probe"])
async def test_expiry_while_waiting_for_sqlite_writer(tmp_path, monkeypatch, operation):
    now = 0
    store = JobStore(tmp_path / "jobs.sqlite3", clock=lambda: now)
    await store.accept_update({"update_id": 1})
    assert await store.claim_next("first", lease_seconds=1)
    blocked = threading.Event()
    connect = store._connect

    def observed():
        db = connect()
        db.set_trace_callback(
            lambda sql: blocked.set() if sql == "BEGIN IMMEDIATE" else None
        )
        return db

    monkeypatch.setattr(store, "_connect", observed)
    attempt = {
        "reserve": lambda: store.begin_delivery_attempts(
            "1", ("item",), owner_id="first"
        ),
        "renew": lambda: store.renew_worker("first"),
        "complete": lambda: store.complete("1", owner_id="first"),
        "probe": store.write_probe,
    }[operation]
    with closing(connect()) as writer:
        writer.execute("BEGIN IMMEDIATE")
        task = asyncio.create_task(attempt())
        try:
            assert await asyncio.to_thread(blocked.wait, 2)
            now = 1
        finally:
            writer.rollback()
    if operation == "probe":
        with pytest.raises(RuntimeError, match="worker lease"):
            await task
    else:
        assert not await task
    assert await store.claim_next("second")
    assert await store.should_deliver("1", item_key="item")


async def test_unowned_write_cannot_reopen_a_worker_reservation(tmp_path):
    store = await running_job(tmp_path / "jobs.sqlite3")
    attempt = await store.begin_delivery_attempts("701", ("item",), owner_id="worker")
    assert attempt
    assert (
        await store.record_delivery("701", "failed", item_key="item")
        is DeliveryOutcome.UNCERTAIN
    )
    assert not await store.begin_delivery_attempts("701", ("item",), owner_id="worker")
    assert await store.finalize_delivery_attempt(
        "701", attempt, {"item": (DeliveryOutcome.SUCCESS, None)}, owner_id="worker"
    )


@pytest.mark.parametrize("duration", [float("nan"), float("inf")])
async def test_nonfinite_lease_never_strands_inbox(tmp_path, duration):
    store = JobStore(tmp_path / "jobs.sqlite3")
    await store.accept_update({"update_id": 1})
    with pytest.raises(ValueError):
        await store.claim_next("worker", lease_seconds=duration)
    assert await store.claim_next("replacement")


async def test_reclaim_with_same_worker_id_cannot_finalize_prior_send(tmp_path):
    now = 0
    store = JobStore(tmp_path / "jobs.sqlite3", clock=lambda: now)
    await store.accept_update({"update_id": 1})
    assert await store.claim_next("worker", lease_seconds=1)
    attempt = await store.begin_delivery_attempts("1", ("item",), owner_id="worker")
    assert attempt
    now = 1
    assert await store.claim_next("worker")
    assert not await store.finalize_delivery_attempt(
        "1", attempt, {"item": (DeliveryOutcome.FAILED, None)}, owner_id="worker"
    )
    assert not await store.should_deliver("1", item_key="item")
    assert await store.begin_delivery_attempts("1", ("other",), owner_id="worker")


async def test_fifo_skips_ineligible_jobs_and_sorts_ties_before_limit(tmp_path):
    now = 0
    store = JobStore(tmp_path / "jobs.sqlite3", clock=lambda: now)
    for update_id in (7, 4, 2, 5, 1, 3):
        await store.accept_update({"update_id": update_id})
    assert (await store.claim_next("worker", lease_seconds=1)).id == "1"
    assert (await store.claim_next("worker")).id == "2"
    await store.record_delivery("3", "uncertain")
    await store.checkpoint("5", {"stage": "retry"})
    now = 1
    await store.accept_update({"update_id": 0})
    first = await store.claim_recoverable_jobs("worker", limit=3)
    assert [job.update_id for job in first] == [1, 4, 5]
    assert first[-1].checkpoint == {"stage": "retry"}
    rest = await store.claim_recoverable_jobs("worker")
    assert [job.update_id for job in rest] == [7, 0]


async def test_locked_admission_closes_failed_transaction_and_remains_retryable(
    tmp_path, monkeypatch
):
    path = tmp_path / "jobs.sqlite3"
    store = JobStore(path, busy_timeout_ms=20)
    await store.initialize()
    connections = observe_connections(monkeypatch, store)
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                await store.accept_update({"update_id": 700})
            assert len(connections) == 1
            assert connections[0].closed
        finally:
            writer.rollback()
            for connection in connections:
                if not connection.closed:
                    connection.close()

    reopened = JobStore(path)
    assert await reopened.get_update(700) is None
    accepted = await reopened.accept_update({"update_id": 700})
    assert accepted.inserted
    assert accepted.job.state is JobState.ACCEPTED


async def test_admission_commit_failure_cannot_acknowledge_or_deduplicate_lost_update(
    tmp_path, monkeypatch
):
    path = tmp_path / "jobs.sqlite3"
    store = JobStore(path)
    await store.initialize()
    connections = observe_connections(monkeypatch, store, fail_commit=True)

    with pytest.raises(sqlite3.OperationalError, match="during commit"):
        await store.accept_update({"update_id": 702})

    assert len(connections) == 1
    assert connections[0].closed
    reopened = JobStore(path)
    assert await reopened.get_update(702) is None
    assert (await reopened.accept_update({"update_id": 702})).inserted
    assert not (await reopened.accept_update({"update_id": 702})).inserted


async def test_album_reservation_failure_rolls_back_every_item_before_retry(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    store = await running_job(path)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            "CREATE TRIGGER reject_second_item BEFORE INSERT ON deliveries "
            "WHEN NEW.item_key = 'second' BEGIN "
            "SELECT RAISE(ABORT, 'synthetic second item failure'); END"
        )

    with pytest.raises(sqlite3.IntegrityError, match="second item failure"):
        await store.begin_delivery_attempts(
            "701", ("first", "second", "third"), owner_id="worker"
        )

    reopened = JobStore(path)
    for item_key in ("first", "second", "third"):
        assert await reopened.delivery_outcome("701", item_key=item_key) is None
    assert not await reopened.has_unsafe_deliveries("701")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("DROP TRIGGER reject_second_item")
    assert await reopened.begin_delivery_attempts(
        "701", ("first", "second", "third"), owner_id="worker"
    )
    for item_key in ("first", "second", "third"):
        assert (
            await reopened.delivery_outcome("701", item_key=item_key)
            is DeliveryOutcome.UNCERTAIN
        )


@pytest.mark.parametrize("outcome", [DeliveryOutcome.SUCCESS, DeliveryOutcome.FAILED])
async def test_receipt_commit_failure_preserves_uncertainty_across_restart(
    tmp_path, monkeypatch, outcome
):
    path = tmp_path / "jobs.sqlite3"
    store = await running_job(path)
    attempt = await store.begin_delivery_attempts("701", ("item",), owner_id="worker")
    assert attempt
    connections = observe_connections(monkeypatch, store, fail_commit=True)

    with pytest.raises(sqlite3.OperationalError, match="during commit"):
        await store.finalize_delivery_attempt(
            "701", attempt, {"item": (outcome, "message:123")}, owner_id="worker"
        )

    assert len(connections) == 1
    assert connections[0].closed
    reopened = JobStore(path)
    assert (
        await reopened.delivery_outcome("701", item_key="item")
        is DeliveryOutcome.UNCERTAIN
    )
    assert await reopened.has_unsafe_deliveries("701")
    assert not await reopened.should_deliver("701", item_key="item")
    with closing(sqlite3.connect(path)) as connection:
        row = connection.execute(
            "SELECT outcome, finalized, delivery_id FROM deliveries "
            "WHERE job_id = '701' AND item_key = 'item'"
        ).fetchone()
    assert row == ("uncertain", 0, None)
