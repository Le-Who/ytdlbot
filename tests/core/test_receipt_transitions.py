from __future__ import annotations

import sqlite3
from contextlib import closing
from itertools import product

import pytest

from app.core.job_store import DeliveryOutcome, JobStore

OWNERS = ("current", "previous")
ACTIONS = [
    *(("reserve", owner, None) for owner in OWNERS),
    *(
        ("finish", owner, outcome)
        for owner, outcome in product(OWNERS, DeliveryOutcome)
    ),
    *(("record", None, outcome) for outcome in DeliveryOutcome),
]


@pytest.mark.parametrize("initial", ["absent", *DeliveryOutcome, *OWNERS])
async def test_receipt_transition_matrix(tmp_path, initial, subtests):
    now = 0
    store = JobStore(tmp_path / "jobs.sqlite3", clock=lambda: now)
    await store.accept_update({"update_id": 1})
    assert await store.claim_next("previous", lease_seconds=1)
    keys = tuple(map(str, range(len(ACTIONS))))
    attempt_id = "unknown"
    if initial == "previous":
        attempt_id = await store.begin_delivery_attempts("1", keys, owner_id="previous")
        assert attempt_id
    now = 1
    assert await store.claim_next("current")
    if initial == "current":
        attempt_id = await store.begin_delivery_attempts("1", keys, owner_id="current")
        assert attempt_id
    if isinstance(initial, DeliveryOutcome):
        for key in keys:
            await store.record_delivery(
                "1", initial, item_key=key, delivery_id="original"
            )

    def receipt(key):
        return db.execute(
            "SELECT outcome, finalized, owner_id, delivery_id FROM deliveries "
            "WHERE job_id='1' AND item_key=?",
            (key,),
        ).fetchone()

    retryable = initial in ("absent", "failed")
    seed = None
    if initial in OWNERS:
        seed = ("uncertain", 0, initial, None)
    elif isinstance(initial, DeliveryOutcome):
        seed = (initial.value, 1, None, "original")
    with closing(sqlite3.connect(store.path)) as db:
        for key, (action, owner, outcome) in zip(keys, ACTIONS, strict=True):
            with subtests.test(action=action, owner=owner, outcome=outcome):
                assert receipt(key) == seed
                expected = seed
                if action == "reserve":
                    allowed = retryable and owner == "current"
                    assert (
                        bool(
                            await store.begin_delivery_attempts(
                                "1", (key,), owner_id=owner
                            )
                        )
                        is allowed
                    )
                    if allowed:
                        expected = ("uncertain", 0, owner, None)
                elif action == "finish":
                    allowed = initial == owner == "current"
                    assert (
                        await store.finalize_delivery_attempt(
                            "1", attempt_id, {key: (outcome, "new")}, owner_id=owner
                        )
                        is allowed
                    )
                    if allowed:
                        expected = (outcome, 1, None, "new")
                else:
                    if retryable:
                        expected = (outcome, 1, None, "new")
                    assert (
                        await store.record_delivery(
                            "1", outcome, item_key=key, delivery_id="new"
                        )
                        == expected[0]
                    )
                assert receipt(key) == expected


@pytest.mark.parametrize("late", list(DeliveryOutcome))
async def test_late_completion_cannot_finish_a_retry_with_same_owner(tmp_path, late):
    store = JobStore(tmp_path / "jobs.sqlite3", clock=lambda: 0)
    await store.accept_update({"update_id": 1})
    assert await store.claim_next("worker")
    first = await store.begin_delivery_attempts(1, ("item",), owner_id="worker")
    assert first
    assert await store.finalize_delivery_attempt(
        1, first, {"item": (DeliveryOutcome.FAILED, None)}, owner_id="worker"
    )
    retry = await store.begin_delivery_attempts(1, ("item",), owner_id="worker")
    assert retry and retry != first
    assert not await store.finalize_delivery_attempt(
        1, first, {"item": (late, "obsolete")}, owner_id="worker"
    )
    assert not await store.begin_delivery_attempts(1, ("item",), owner_id="worker")
    assert await store.delivery_outcome(1, item_key="item") is DeliveryOutcome.UNCERTAIN
    assert await store.finalize_delivery_attempt(
        1, retry, {"item": (DeliveryOutcome.SUCCESS, "42")}, owner_id="worker"
    )
    assert await store.delivery_outcome(1, item_key="item") is DeliveryOutcome.SUCCESS


async def test_mixed_attempt_results_cannot_partially_commit(tmp_path):
    store = JobStore(tmp_path / "jobs.sqlite3")
    await store.accept_update({"update_id": 1})
    assert await store.claim_next("worker")
    first = await store.begin_delivery_attempts(1, ("a",), owner_id="worker")
    assert first
    assert await store.begin_delivery_attempts(1, ("b",), owner_id="worker")
    results = {
        "a": (DeliveryOutcome.FAILED, None),
        "b": (DeliveryOutcome.SUCCESS, "42"),
    }
    with pytest.raises(RuntimeError, match="no longer owns"):
        await store.finalize_delivery_attempt(1, first, results, owner_id="worker")
    assert await JobStore(store.path).delivery_outcomes(1) == {
        "a": DeliveryOutcome.UNCERTAIN,
        "b": DeliveryOutcome.UNCERTAIN,
    }
