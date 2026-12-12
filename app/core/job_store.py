"""Durable webhook inbox and delivery deduplication backed by SQLite WAL."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, TypeVar, cast
from uuid import uuid4


class JobState(StrEnum):
    ACCEPTED = "accepted"
    RUNNING = "running"
    CHECKPOINTED = "checkpointed"
    COMPLETED = "completed"
    FAILED = "failed"


class DeliveryOutcome(StrEnum):
    SUCCESS = "success"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


class EvidenceCancellation(StrEnum):
    UNCONFIRMED = "unconfirmed"
    REQUESTED = "requested"
    CONFIRMED = "confirmed"


@dataclass(frozen=True, slots=True)
class JobRecord:
    id: str
    update_id: int
    payload: dict[str, Any]
    state: JobState
    owner_id: str | None = None
    checkpoint: dict[str, Any] | None = None
    error: str | None = None
    evidence_job: bool = False


@dataclass(frozen=True, slots=True)
class AcceptedUpdate:
    job: JobRecord
    inserted: bool


@dataclass(slots=True)
class _DeliveryJobContext:
    store: JobStore
    job_id: str
    owner_id: str | None = None
    error: BaseException | None = None


_delivery_job: contextvars.ContextVar[_DeliveryJobContext | None] = (
    contextvars.ContextVar("delivery_job", default=None)
)


_TELEGRAM_UPDATE_FIELDS = frozenset(
    {
        "business_connection",
        "business_message",
        "callback_query",
        "channel_post",
        "chat_boost",
        "chat_join_request",
        "chat_member",
        "chosen_inline_result",
        "deleted_business_messages",
        "edited_business_message",
        "edited_channel_post",
        "edited_message",
        "inline_query",
        "message",
        "message_reaction",
        "message_reaction_count",
        "my_chat_member",
        "poll",
        "poll_answer",
        "pre_checkout_query",
        "purchased_paid_media",
        "removed_chat_boost",
        "shipping_query",
    }
)

type DeliveryResults = Mapping[str, tuple[DeliveryOutcome, str | None]]

_T = TypeVar("_T")
_EVIDENCE_ID = re.compile(r"[A-Za-z0-9:_.-]{1,200}")


def evidence_update_id(correlation_id: str) -> int:
    digest = hashlib.sha256(correlation_id.encode("utf-8")).digest()
    return 1_000_000_000 + int.from_bytes(digest[:4], "big") % 1_000_000_000


class JobStore:
    """A small one-process durable queue with explicit recovery semantics."""

    CURRENT_SCHEMA_VERSION = 4
    DEFAULT_PATH = Path(os.getenv("YTDLBOT_JOB_DB", "/srv/ytdlbot/state/jobs.sqlite3"))

    def __init__(
        self,
        path: str | Path = DEFAULT_PATH,
        *,
        busy_timeout_ms: int = 5_000,
        payload_retention_seconds: float = 7 * 24 * 60 * 60,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if busy_timeout_ms <= 0:
            raise ValueError("busy_timeout_ms must be positive")
        if (
            not math.isfinite(payload_retention_seconds)
            or payload_retention_seconds < 0
        ):
            raise ValueError(
                "payload_retention_seconds must be finite and non-negative"
            )
        self.path = Path(path)
        self.busy_timeout_ms = busy_timeout_ms
        self.payload_retention_seconds = payload_retention_seconds
        self._clock = clock
        self._initialized = False
        self._initialize_lock = threading.Lock()
        self.work_available = asyncio.Event()

    async def initialize(self) -> None:
        if not self._initialized:
            await asyncio.to_thread(self._initialize_sync)

    async def close(self) -> None:
        """Connections are operation-scoped, so closing requires no I/O."""

    async def schema_version(self) -> int:
        await self.initialize()
        return await asyncio.to_thread(self._pragma_int, "user_version")

    async def journal_mode(self) -> str:
        await self.initialize()
        return await asyncio.to_thread(self._pragma_text, "journal_mode")

    async def busy_timeout(self) -> int:
        await self.initialize()
        return await asyncio.to_thread(self._pragma_int, "busy_timeout")

    async def write_probe(self) -> None:
        """Prove that a bounded immediate write transaction can be acquired."""

        await self._run(self._write_probe_sync)

    async def accept_update(self, payload: Mapping[str, Any]) -> AcceptedUpdate:
        return await self._admit(*_minimal_update_payload(payload))

    async def accept_evidence_update(
        self, payload: Mapping[str, Any], correlation_id: str
    ) -> bool:
        update_id, encoded = _minimal_update_payload(payload)
        if not _EVIDENCE_ID.fullmatch(correlation_id) or (
            update_id != evidence_update_id(correlation_id)
        ):
            return False
        accepted = await self._admit(update_id, encoded, correlation_id)
        return accepted.inserted

    async def _admit(
        self, update_id: int, encoded: str, correlation_id: str | None = None
    ) -> AcceptedUpdate:
        accepted = await self._run(
            self._accept_update_sync, update_id, encoded, correlation_id
        )
        if accepted.inserted:
            self.work_available.set()
        return accepted

    async def request_evidence_cancellation(
        self, correlation_id: str
    ) -> EvidenceCancellation:
        if not _EVIDENCE_ID.fullmatch(correlation_id):
            return EvidenceCancellation.UNCONFIRMED
        return await self._run(self._request_evidence_cancellation_sync, correlation_id)

    async def evidence_cancellation_status(
        self, correlation_id: str
    ) -> EvidenceCancellation:
        return await self._run(self._evidence_cancellation_status_sync, correlation_id)

    async def evidence_cancellation_requested(self, job_id: str) -> bool:
        return await self._run(self._evidence_cancellation_requested_sync, job_id)

    async def confirm_evidence_cancellation(self, job_id: str, owner_id: str) -> bool:
        return await self._run(
            self._confirm_evidence_cancellation_sync, job_id, owner_id
        )

    async def get_update(self, update_id: int) -> JobRecord | None:
        return await self._run(self._get_update_sync, update_id)

    async def has_unsafe_deliveries(self, job_id: str) -> bool:
        """Whether a whole-request retry could repeat a sent/uncertain item."""
        return await self._run(self._has_unsafe_deliveries_sync, job_id)

    async def supersede_failed_job(
        self, job_id: str, *, successor_id: str, owner_id: str
    ) -> bool:
        """Retire the latest failed attempt under a live successor's ownership.

        Follow earlier supersessions because the request cache may still hold
        an older job ID after a transient cache write failure.
        """
        return await self._run(
            self._supersede_failed_job_sync,
            job_id,
            successor_id,
            owner_id,
        )

    async def begin_retry_token(self, token: str) -> bool:
        """Claim a polling retry, retaining uncertainty across process restarts."""
        return await self._run(self._begin_retry_token_sync, token)

    async def acquire_worker(self, owner_id: str, *, lease_seconds: float = 30) -> bool:
        _validate_owner(owner_id)
        _validate_lease(lease_seconds)
        return await self._run(
            self._acquire_worker_sync,
            owner_id,
            lease_seconds,
        )

    async def renew_worker(self, owner_id: str, *, lease_seconds: float = 30) -> bool:
        _validate_owner(owner_id)
        _validate_lease(lease_seconds)
        return await self._run(
            self._renew_worker_sync,
            owner_id,
            lease_seconds,
        )

    async def release_worker(self, owner_id: str) -> None:
        _validate_owner(owner_id)
        await self._run(self._release_worker_sync, owner_id)

    async def claim_next(
        self,
        owner_id: str,
        *,
        lease_seconds: float = 30,
    ) -> JobRecord | None:
        jobs = await self.claim_recoverable_jobs(
            owner_id,
            limit=1,
            lease_seconds=lease_seconds,
        )
        return jobs[0] if jobs else None

    async def claim_recoverable_jobs(
        self,
        owner_id: str = "recovery",
        *,
        limit: int = 100,
        lease_seconds: float = 30,
    ) -> list[JobRecord]:
        _validate_owner(owner_id)
        _validate_lease(lease_seconds)
        if limit <= 0:
            raise ValueError("limit must be positive")
        return await self._run(
            self._claim_recoverable_jobs_sync,
            owner_id,
            limit,
            lease_seconds,
        )

    async def renew_claim(
        self,
        job_id: str | int,
        owner_id: str,
        *,
        lease_seconds: float = 30,
    ) -> bool:
        _validate_owner(owner_id)
        _validate_lease(lease_seconds)
        return await self._run(
            self._renew_claim_sync,
            str(job_id),
            owner_id,
            lease_seconds,
        )

    async def checkpoint(
        self,
        job_id: str | int,
        checkpoint: Mapping[str, Any] | None = None,
        *,
        owner_id: str | None = None,
    ) -> bool:
        encoded = _encode_json(dict(checkpoint)) if checkpoint is not None else None
        return await self._run(
            self._transition_sync,
            str(job_id),
            JobState.CHECKPOINTED,
            encoded,
            None,
            owner_id,
        )

    async def complete(self, job_id: str | int, *, owner_id: str | None = None) -> bool:
        return await self._run(
            self._transition_sync,
            str(job_id),
            JobState.COMPLETED,
            None,
            None,
            owner_id,
        )

    async def fail(
        self,
        job_id: str | int,
        error: str,
        *,
        owner_id: str | None = None,
    ) -> bool:
        return await self._run(
            self._transition_sync,
            str(job_id),
            JobState.FAILED,
            None,
            error[:2_000],
            owner_id,
        )

    async def record_delivery(
        self,
        job_id: str | int,
        outcome: DeliveryOutcome | str,
        *,
        item_key: str = "__job__",
        delivery_id: str | None = None,
    ) -> DeliveryOutcome:
        parsed = DeliveryOutcome(outcome)
        if not item_key:
            raise ValueError("item_key must not be empty")
        return await self._run(
            self._record_delivery_sync,
            str(job_id),
            item_key,
            parsed,
            delivery_id,
        )

    async def begin_delivery_attempts(
        self,
        job_id: str | int,
        item_keys: tuple[str, ...],
        *,
        owner_id: str,
    ) -> str | None:
        _validate_owner(owner_id)
        if not item_keys or not all(item_keys) or len(set(item_keys)) != len(item_keys):
            raise ValueError("delivery keys must be nonempty and unique")
        return await self._run(
            self._begin_delivery_attempts_sync, str(job_id), item_keys, owner_id
        )

    async def finalize_delivery_attempt(
        self,
        job_id: str | int,
        attempt_id: str,
        results: DeliveryResults,
        *,
        owner_id: str,
    ) -> bool:
        _validate_owner(owner_id)
        if not attempt_id or not results or not all(results):
            raise ValueError("delivery attempt and item keys must not be empty")
        return await self._run(
            self._finalize_delivery_attempt_sync,
            str(job_id),
            attempt_id,
            dict(results),
            owner_id,
        )

    async def delivery_outcomes(self, job_id: str | int) -> dict[str, DeliveryOutcome]:
        return await self._run(self._delivery_outcomes_sync, str(job_id))

    async def delivery_outcome(
        self,
        job_id: str | int,
        *,
        item_key: str = "__job__",
    ) -> DeliveryOutcome | None:
        return (await self.delivery_outcomes(job_id)).get(item_key)

    async def should_deliver(
        self,
        job_id: str | int,
        *,
        item_key: str = "__job__",
    ) -> bool:
        outcome = await self.delivery_outcome(job_id, item_key=item_key)
        return outcome not in {DeliveryOutcome.SUCCESS, DeliveryOutcome.UNCERTAIN}

    async def has_failed_deliveries(self, job_id: str | int) -> bool:
        return await self._run(self._has_failed_deliveries_sync, str(job_id))

    async def requeue_failed_deliveries(self, *, limit: int = 100) -> int:
        if limit <= 0:
            raise ValueError("limit must be positive")
        return await self._run(
            self._requeue_failed_deliveries_sync,
            limit,
        )

    async def purge_expired_payloads(self, *, limit: int = 1_000) -> int:
        if limit <= 0:
            raise ValueError("limit must be positive")
        return await self._run(
            self._purge_expired_payloads_sync,
            limit,
        )

    async def _run(self, operation: Callable[..., _T], *args: Any) -> _T:
        await self.initialize()
        return await asyncio.to_thread(operation, *args)

    def _initialize_sync(self) -> None:
        with self._initialize_lock:
            if self._initialized:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = self._connect()
            try:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = NORMAL")
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version > self.CURRENT_SCHEMA_VERSION:
                    raise RuntimeError(
                        f"job database schema {version} is newer than supported "
                        f"schema {self.CURRENT_SCHEMA_VERSION}"
                    )
                connection.execute("BEGIN IMMEDIATE")
                try:
                    if version < 1:
                        self._migrate_to_v1(connection)
                        version = 1
                    if version < 2:
                        self._migrate_to_v2(connection)
                        version = 2
                    if version < 3:
                        self._migrate_to_v3(connection)
                        version = 3
                    if version < 4:
                        self._migrate_to_v4(connection)
                        version = 4
                    self._ensure_evidence_controls(connection)
                    if not connection.execute(
                        "SELECT 1 FROM pragma_table_info('deliveries') WHERE name='attempt_id'"
                    ).fetchone():
                        connection.execute(
                            "ALTER TABLE deliveries ADD COLUMN attempt_id TEXT"
                        )
                    connection.execute(
                        "CREATE INDEX IF NOT EXISTS jobs_fifo_idx "
                        "ON jobs(accepted_at, update_id) "
                        "WHERE state IN ('accepted', 'running', 'checkpointed')"
                    )
                    connection.execute(
                        "CREATE INDEX IF NOT EXISTS jobs_expiry_idx "
                        "ON jobs(payload_expires_at, update_id) "
                        "WHERE state IN ('completed', 'failed')"
                    )
                    connection.execute(f"PRAGMA user_version = {version}")
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
            finally:
                connection.close()
            self._initialized = True

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=self.busy_timeout_ms / 1_000,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @staticmethod
    def _migrate_to_v1(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                update_id INTEGER NOT NULL UNIQUE,
                payload TEXT NOT NULL,
                state TEXT NOT NULL CHECK (
                    state IN ('accepted', 'running', 'checkpointed', 'completed', 'failed')
                ),
                owner_id TEXT,
                claim_expires_at REAL,
                checkpoint TEXT,
                error TEXT,
                payload_expires_at REAL NOT NULL,
                accepted_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS jobs_recovery_idx "
            "ON jobs(state, claim_expires_at, accepted_at)"
        )

    @staticmethod
    def _migrate_to_v2(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS deliveries (
                job_id TEXT NOT NULL,
                item_key TEXT NOT NULL,
                outcome TEXT NOT NULL CHECK (
                    outcome IN ('success', 'failed', 'uncertain')
                ),
                delivery_id TEXT,
                updated_at REAL NOT NULL,
                PRIMARY KEY (job_id, item_key)
            )
            """
        )

    @staticmethod
    def _migrate_to_v3(connection: sqlite3.Connection) -> None:
        columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(deliveries)").fetchall()
        }
        if "finalized" not in columns:
            connection.execute(
                "ALTER TABLE deliveries ADD COLUMN "
                "finalized INTEGER NOT NULL DEFAULT 1 CHECK (finalized IN (0, 1))"
            )
        if "owner_id" not in columns:
            connection.execute("ALTER TABLE deliveries ADD COLUMN owner_id TEXT")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS worker_lease (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                owner_id TEXT NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )

    @staticmethod
    def _migrate_to_v4(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS health_probe (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                generation INTEGER NOT NULL CHECK (generation >= 0)
            )
            """
        )
        connection.execute(
            "INSERT OR IGNORE INTO health_probe(singleton, generation) VALUES (1, 0)"
        )

    @staticmethod
    def _ensure_evidence_controls(connection: sqlite3.Connection) -> None:
        """Add acceptance-only metadata while preserving schema v4 readers."""
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS evidence_jobs (
                job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
                correlation_id TEXT NOT NULL UNIQUE,
                cancellation TEXT NOT NULL DEFAULT 'active' CHECK (
                    cancellation IN ('active', 'requested', 'confirmed')
                )
            )
            """
        )

    def _pragma_int(self, name: str) -> int:
        with closing(self._connect()) as connection:
            return int(connection.execute(f"PRAGMA {name}").fetchone()[0])

    def _pragma_text(self, name: str) -> str:
        with closing(self._connect()) as connection:
            return str(connection.execute(f"PRAGMA {name}").fetchone()[0]).lower()

    def _write_probe_sync(self) -> None:
        with self._transaction(timeout_ms=min(self.busy_timeout_ms, 500)) as (
            connection,
            now,
        ):
            lease = connection.execute(
                "SELECT 1 FROM worker_lease WHERE singleton = 1 AND expires_at > ?",
                (now,),
            ).fetchone()
            if lease is None:
                raise RuntimeError("durable worker lease is not live")
            updated = connection.execute(
                "UPDATE health_probe SET generation = generation + 1 "
                "WHERE singleton = 1"
            )
            if updated.rowcount != 1:
                raise RuntimeError("durable health probe state is missing")

    def _accept_update_sync(
        self,
        update_id: int,
        encoded: str,
        evidence_correlation_id: str | None,
    ) -> AcceptedUpdate:
        with self._transaction() as (connection, now):
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO jobs (
                    job_id, update_id, payload, state, payload_expires_at,
                    accepted_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(update_id),
                    update_id,
                    encoded,
                    JobState.ACCEPTED,
                    now + self.payload_retention_seconds,
                    now,
                    now,
                ),
            )
            if cursor.rowcount == 1 and evidence_correlation_id is not None:
                connection.execute(
                    "INSERT INTO evidence_jobs(job_id, correlation_id) VALUES (?, ?)",
                    (str(update_id), evidence_correlation_id),
                )
            row = _update_row(connection, update_id)
        if row is None:  # pragma: no cover
            raise RuntimeError("accepted update was not persisted")
        return AcceptedUpdate(_row_to_job(row), cursor.rowcount == 1)

    def _request_evidence_cancellation_sync(
        self, correlation_id: str
    ) -> EvidenceCancellation:
        with self._transaction() as (connection, now):
            row = _evidence_job(connection, correlation_id)
            if row is None or row["cancellation"] == "confirmed":
                return _evidence_cancellation_status(row)
            job_id = str(row["job_id"])
            if row["state"] == JobState.ACCEPTED:
                _finish_evidence_job(connection, job_id, now)
                return EvidenceCancellation.CONFIRMED
            connection.execute(
                "UPDATE evidence_jobs SET cancellation = 'requested' WHERE job_id = ?",
                (job_id,),
            )
            if row["state"] == JobState.RUNNING:
                return EvidenceCancellation.REQUESTED
            return EvidenceCancellation.UNCONFIRMED

    def _evidence_cancellation_status_sync(
        self, correlation_id: str
    ) -> EvidenceCancellation:
        with closing(self._connect()) as connection:
            return _evidence_cancellation_status(
                _evidence_job(connection, correlation_id)
            )

    def _evidence_cancellation_requested_sync(self, job_id: str) -> bool:
        with closing(self._connect()) as connection:
            return _evidence_cancellation_requested(connection, job_id)

    def _confirm_evidence_cancellation_sync(self, job_id: str, owner_id: str) -> bool:
        with self._transaction() as (connection, now):
            if not _owns_live_job(connection, job_id, owner_id, now):
                return False
            if not _evidence_cancellation_requested(connection, job_id):
                return False
            _finish_evidence_job(connection, job_id, now)
            return True

    def _get_update_sync(self, update_id: int) -> JobRecord | None:
        with closing(self._connect()) as connection:
            row = _update_row(connection, update_id)
        return _row_to_job(row) if row is not None else None

    def _acquire_worker_sync(
        self,
        owner_id: str,
        lease_seconds: float,
    ) -> bool:
        with self._transaction() as (connection, now):
            return self._acquire_worker_in_transaction(
                connection,
                owner_id,
                lease_seconds,
                now,
            )

    @staticmethod
    def _acquire_worker_in_transaction(
        connection: sqlite3.Connection,
        owner_id: str,
        lease_seconds: float,
        now: float,
    ) -> bool:
        cursor = connection.execute(
            """
            INSERT INTO worker_lease(singleton, owner_id, expires_at)
            VALUES (1, ?, ?)
            ON CONFLICT(singleton) DO UPDATE SET
                owner_id = excluded.owner_id,
                expires_at = excluded.expires_at
            WHERE worker_lease.owner_id = excluded.owner_id
               OR worker_lease.expires_at <= ?
            """,
            (owner_id, now + lease_seconds, now),
        )
        return cursor.rowcount == 1

    def _renew_worker_sync(
        self,
        owner_id: str,
        lease_seconds: float,
    ) -> bool:
        with self._transaction() as (connection, now):
            cursor = connection.execute(
                "UPDATE worker_lease SET expires_at = ? "
                "WHERE singleton = 1 AND owner_id = ? AND expires_at > ?",
                (now + lease_seconds, owner_id, now),
            )
        return cursor.rowcount == 1

    def _release_worker_sync(self, owner_id: str) -> None:
        with self._transaction() as (connection, _):
            connection.execute(
                "DELETE FROM worker_lease WHERE singleton = 1 AND owner_id = ?",
                (owner_id,),
            )

    def _claim_recoverable_jobs_sync(
        self,
        owner_id: str,
        limit: int,
        lease_seconds: float,
    ) -> list[JobRecord]:
        with self._transaction() as (connection, now):
            if not self._acquire_worker_in_transaction(
                connection, owner_id, lease_seconds, now
            ):
                return []
            rows = connection.execute(
                """
                SELECT jobs.job_id
                FROM jobs INDEXED BY jobs_fifo_idx
                WHERE jobs.state IN ('accepted', 'running', 'checkpointed')
                  AND (jobs.state != 'running' OR jobs.claim_expires_at IS NULL
                       OR jobs.claim_expires_at <= ?)
                AND NOT EXISTS (
                    SELECT 1 FROM deliveries
                    WHERE deliveries.job_id = jobs.job_id
                      AND deliveries.item_key = '__job__'
                      AND deliveries.outcome IN ('success', 'uncertain')
                )
                AND NOT EXISTS (
                    SELECT 1 FROM evidence_jobs
                    WHERE evidence_jobs.job_id = jobs.job_id
                      AND evidence_jobs.cancellation != 'active'
                )
                ORDER BY jobs.accepted_at, jobs.update_id
                LIMIT ?
                """,
                (now, limit),
            ).fetchall()
            if not rows:
                return []
            job_ids = [str(row["job_id"]) for row in rows]
            placeholders = ",".join("?" for _ in job_ids)
            connection.execute(
                f"""
                UPDATE deliveries SET finalized = 1, owner_id = NULL, attempt_id = NULL
                WHERE job_id IN ({placeholders}) AND owner_id = ?
                  AND outcome = 'uncertain' AND finalized = 0
                """,
                (*job_ids, owner_id),
            )
            connection.execute(
                f"""
                UPDATE jobs
                SET state = 'running', owner_id = ?, claim_expires_at = ?, updated_at = ?
                WHERE job_id IN ({placeholders})
                """,
                (owner_id, now + lease_seconds, now, *job_ids),
            )
            claimed = connection.execute(
                f"""
                SELECT jobs.*, evidence_jobs.job_id IS NOT NULL AS evidence_job
                FROM jobs LEFT JOIN evidence_jobs ON evidence_jobs.job_id = jobs.job_id
                WHERE jobs.job_id IN ({placeholders})
                ORDER BY jobs.accepted_at, jobs.update_id
                """,
                job_ids,
            ).fetchall()
        return [_row_to_job(row) for row in claimed]

    def _renew_claim_sync(
        self,
        job_id: str,
        owner_id: str,
        lease_seconds: float,
    ) -> bool:
        with self._transaction() as (connection, now):
            cursor = connection.execute(
                """
                UPDATE jobs SET claim_expires_at = ?, updated_at = ?
                WHERE job_id = ? AND state = 'running' AND owner_id = ?
                  AND claim_expires_at > ?
                  AND EXISTS (
                      SELECT 1 FROM worker_lease
                      WHERE singleton = 1 AND owner_id = ? AND expires_at > ?
                  )
                """,
                (now + lease_seconds, now, job_id, owner_id, now, owner_id, now),
            )
        return cursor.rowcount == 1

    def _transition_sync(
        self,
        job_id: str,
        state: JobState,
        checkpoint: str | None,
        error: str | None,
        owner_id: str | None,
    ) -> bool:
        with self._transaction() as (connection, now):
            if owner_id is not None and not _owns_live_job(
                connection, job_id, owner_id, now
            ):
                return False
            cursor = connection.execute(
                """
                UPDATE jobs
                SET state = ?, owner_id = NULL, claim_expires_at = NULL,
                    checkpoint = COALESCE(?, checkpoint), error = ?, updated_at = ?
                WHERE job_id = ? AND state IN ('accepted', 'running', 'checkpointed')
                """,
                (state, checkpoint, error, now, job_id),
            )
        return cursor.rowcount == 1

    def _record_delivery_sync(
        self,
        job_id: str,
        item_key: str,
        outcome: DeliveryOutcome,
        delivery_id: str | None,
    ) -> DeliveryOutcome:
        with self._transaction() as (connection, now):
            connection.execute(
                """
                INSERT INTO deliveries(
                    job_id, item_key, outcome, delivery_id, updated_at,
                    finalized, owner_id
                )
                VALUES (?, ?, ?, ?, ?, 1, NULL)
                ON CONFLICT(job_id, item_key) DO UPDATE SET
                    outcome = excluded.outcome,
                    delivery_id = excluded.delivery_id,
                    updated_at = excluded.updated_at,
                    finalized = 1
                WHERE deliveries.owner_id IS NULL
                  AND (deliveries.finalized = 0 OR deliveries.outcome = 'failed')
                """,
                (job_id, item_key, outcome, delivery_id, now),
            )
            row = connection.execute(
                "SELECT outcome FROM deliveries WHERE job_id = ? AND item_key = ?",
                (job_id, item_key),
            ).fetchone()
        if row is None:  # pragma: no cover
            raise RuntimeError("delivery outcome was not persisted")
        return DeliveryOutcome(row["outcome"])

    def _begin_delivery_attempts_sync(
        self, job_id: str, item_keys: tuple[str, ...], owner_id: str
    ) -> str | None:
        with self._transaction() as (connection, now):
            if not _owns_live_job(connection, job_id, owner_id, now):
                return None
            if _evidence_cancellation_requested(connection, job_id):
                return None
            placeholders = ",".join("?" for _ in item_keys)
            if connection.execute(
                f"SELECT 1 FROM deliveries WHERE job_id = ? AND outcome != 'failed' "
                f"AND item_key IN ({placeholders}) LIMIT 1",
                (job_id, *item_keys),
            ).fetchone():
                return None
            attempt_id = uuid4().hex
            cursor = connection.executemany(
                """
                INSERT INTO deliveries(
                    job_id, item_key, outcome, updated_at, finalized, owner_id, attempt_id
                ) VALUES (?, ?, 'uncertain', ?, 0, ?, ?)
                ON CONFLICT(job_id, item_key) DO UPDATE SET
                    outcome = 'uncertain', delivery_id = NULL,
                    updated_at = excluded.updated_at, finalized = 0,
                    owner_id = excluded.owner_id, attempt_id = excluded.attempt_id
                WHERE deliveries.outcome = 'failed'
                """,
                ((job_id, key, now, owner_id, attempt_id) for key in item_keys),
            )
            if cursor.rowcount != len(item_keys):
                raise RuntimeError("delivery attempt reservation was not persisted")
        return attempt_id

    def _finalize_delivery_attempt_sync(
        self, job_id: str, attempt_id: str, results: DeliveryResults, owner_id: str
    ) -> bool:
        with self._transaction() as (connection, now):
            if not _owns_live_job(connection, job_id, owner_id, now):
                return False
            cursor = connection.executemany(
                """
                UPDATE deliveries
                SET outcome = ?, delivery_id = ?, updated_at = ?,
                    finalized = 1, owner_id = NULL, attempt_id = NULL
                WHERE job_id = ? AND item_key = ? AND finalized = 0
                  AND owner_id = ? AND attempt_id = ?
                """,
                (
                    (outcome, delivery_id, now, job_id, key, owner_id, attempt_id)
                    for key, (outcome, delivery_id) in results.items()
                ),
            )
            if cursor.rowcount == 0:
                return False
            if cursor.rowcount != len(results):
                raise RuntimeError("delivery attempt no longer owns all items")
        return True

    def _delivery_outcomes_sync(self, job_id: str) -> dict[str, DeliveryOutcome]:
        with closing(self._connect()) as connection:
            return {
                key: DeliveryOutcome(outcome)
                for key, outcome in connection.execute(
                    "SELECT item_key, outcome FROM deliveries WHERE job_id = ?",
                    (job_id,),
                )
            }

    def _has_unsafe_deliveries_sync(self, job_id: str) -> bool:
        with closing(self._connect()) as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM deliveries WHERE job_id = ? AND outcome != 'failed' LIMIT 1",
                    (job_id,),
                ).fetchone()
                is not None
            )

    def _begin_retry_token_sync(self, token: str) -> bool:
        with self._transaction() as (connection, now):
            cursor = connection.execute(
                """
                INSERT INTO deliveries(job_id, item_key, outcome, updated_at, finalized)
                VALUES (?, '__job__', 'uncertain', ?, 0)
                ON CONFLICT(job_id, item_key) DO UPDATE SET
                    outcome = 'uncertain', updated_at = excluded.updated_at, finalized = 0
                WHERE deliveries.outcome = 'failed' AND deliveries.finalized = 1
                """,
                (f"retry:{token}", now),
            )
        return cursor.rowcount == 1

    def _supersede_failed_job_sync(
        self, job_id: str, successor_id: str, owner_id: str
    ) -> bool:
        with self._transaction() as (connection, now):
            if not _owns_live_job(connection, successor_id, owner_id, now):
                return False
            visited: set[str] = set()
            while job_id != successor_id:
                if job_id in visited:
                    return False
                visited.add(job_id)
                row = connection.execute(
                    "SELECT state, checkpoint FROM jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
                if row is None or _evidence_cancellation_requested(connection, job_id):
                    return False
                if (
                    connection.execute(
                        "SELECT 1 FROM deliveries WHERE job_id = ? AND outcome != 'failed' LIMIT 1",
                        (job_id,),
                    ).fetchone()
                    is not None
                ):
                    return False
                checkpoint = json.loads(row["checkpoint"]) if row["checkpoint"] else {}
                if row["state"] == JobState.COMPLETED:
                    next_id = checkpoint.get("superseded_by")
                    if not isinstance(next_id, str):
                        return False
                    job_id = next_id
                    continue
                if row["state"] not in {JobState.FAILED, JobState.CHECKPOINTED}:
                    return False
                checkpoint["superseded_by"] = successor_id
                connection.execute(
                    "UPDATE jobs SET state = 'completed', owner_id = NULL, claim_expires_at = NULL, "
                    "checkpoint = ?, error = NULL, updated_at = ? WHERE job_id = ?",
                    (_encode_json(checkpoint), now, job_id),
                )
                return True
            return True

    def _has_failed_deliveries_sync(self, job_id: str) -> bool:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT 1 FROM deliveries WHERE job_id = ? AND outcome = 'failed' "
                "LIMIT 1",
                (job_id,),
            ).fetchone()
        return row is not None

    def _requeue_failed_deliveries_sync(self, limit: int) -> int:
        with self._transaction() as (connection, now):
            rows = connection.execute(
                """
                SELECT job_id FROM jobs
                WHERE state = 'failed'
                  AND NOT EXISTS (
                      SELECT 1 FROM evidence_jobs
                      WHERE evidence_jobs.job_id = jobs.job_id
                        AND evidence_jobs.cancellation != 'active'
                  )
                  AND EXISTS (
                      SELECT 1 FROM deliveries
                      WHERE deliveries.job_id = jobs.job_id
                        AND deliveries.outcome = 'failed'
                  )
                ORDER BY updated_at, update_id
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            if rows:
                job_ids = [str(row["job_id"]) for row in rows]
                placeholders = ",".join("?" for _ in job_ids)
                connection.execute(
                    f"""
                    UPDATE jobs
                    SET state = 'checkpointed', error = NULL, updated_at = ?
                    WHERE job_id IN ({placeholders}) AND state = 'failed'
                    """,
                    (now, *job_ids),
                )
        return len(rows)

    def _purge_expired_payloads_sync(self, limit: int) -> int:
        with self._transaction() as (connection, now):
            rows = connection.execute(
                """
                SELECT job_id, update_id FROM jobs INDEXED BY jobs_expiry_idx
                WHERE state IN ('completed', 'failed')
                  AND payload_expires_at <= ?
                  AND NOT (
                      state = 'failed' AND EXISTS (
                          SELECT 1 FROM deliveries
                          WHERE deliveries.job_id = jobs.job_id
                            AND deliveries.outcome = 'failed'
                      )
                  )
                ORDER BY payload_expires_at, update_id
                LIMIT ?
                """,
                (now, limit),
            ).fetchall()
            for row in rows:
                connection.execute(
                    "UPDATE jobs SET payload = ?, payload_expires_at = ? WHERE job_id = ?",
                    (
                        _encode_json({"update_id": int(row["update_id"])}),
                        float("inf"),
                        str(row["job_id"]),
                    ),
                )
        return len(rows)

    @contextmanager
    def _transaction(
        self, *, timeout_ms: int | None = None
    ) -> Iterator[tuple[sqlite3.Connection, float]]:
        with closing(self._connect()) as connection:
            if timeout_ms is not None:
                connection.execute(f"PRAGMA busy_timeout = {timeout_ms}")
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection, self._clock()
                connection.commit()
            except BaseException:
                connection.rollback()
                raise


def _minimal_update_payload(payload: Mapping[str, Any]) -> tuple[int, str]:
    raw_update_id = payload.get("update_id")
    if isinstance(raw_update_id, bool) or not isinstance(raw_update_id, int):
        raise TypeError("Telegram update_id must be an integer")
    minimal: dict[str, Any] = {"update_id": raw_update_id}
    for key in _TELEGRAM_UPDATE_FIELDS:
        if key in payload and payload[key] is not None:
            minimal[key] = payload[key]
    return raw_update_id, _encode_json(minimal)


def _update_row(connection: sqlite3.Connection, update_id: int) -> sqlite3.Row | None:
    row = connection.execute(
        """
        SELECT jobs.*, evidence_jobs.job_id IS NOT NULL AS evidence_job
        FROM jobs LEFT JOIN evidence_jobs ON evidence_jobs.job_id = jobs.job_id
        WHERE jobs.update_id = ?
        """,
        (update_id,),
    ).fetchone()
    return cast(sqlite3.Row | None, row)


def _row_to_job(row: sqlite3.Row) -> JobRecord:
    checkpoint = json.loads(row["checkpoint"]) if row["checkpoint"] else None
    return JobRecord(
        id=str(row["job_id"]),
        update_id=int(row["update_id"]),
        payload=json.loads(row["payload"]),
        state=JobState(row["state"]),
        owner_id=row["owner_id"],
        checkpoint=checkpoint,
        error=row["error"],
        evidence_job=bool(row["evidence_job"]),
    )


def _encode_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _evidence_job(
    connection: sqlite3.Connection, correlation_id: str
) -> sqlite3.Row | None:
    row = connection.execute(
        """
        SELECT jobs.job_id, jobs.state, evidence_jobs.cancellation
        FROM evidence_jobs JOIN jobs ON jobs.job_id = evidence_jobs.job_id
        WHERE evidence_jobs.correlation_id = ?
        """,
        (correlation_id,),
    ).fetchone()
    return cast(sqlite3.Row | None, row)


def _evidence_cancellation_status(row: sqlite3.Row | None) -> EvidenceCancellation:
    if row is not None:
        if row["cancellation"] == "confirmed":
            return EvidenceCancellation.CONFIRMED
        if row["cancellation"] == "requested" and row["state"] == JobState.RUNNING:
            return EvidenceCancellation.REQUESTED
    return EvidenceCancellation.UNCONFIRMED


def _evidence_cancellation_requested(
    connection: sqlite3.Connection, job_id: str
) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM evidence_jobs WHERE job_id = ? AND cancellation = 'requested'",
            (job_id,),
        ).fetchone()
        is not None
    )


def _finish_evidence_job(
    connection: sqlite3.Connection, job_id: str, now: float
) -> None:
    connection.execute(
        """
        UPDATE jobs
        SET state = 'completed', owner_id = NULL, claim_expires_at = NULL,
            error = NULL, updated_at = ?
        WHERE job_id = ?
        """,
        (now, job_id),
    )
    connection.execute(
        "UPDATE evidence_jobs SET cancellation = 'confirmed' WHERE job_id = ?",
        (job_id,),
    )


def _validate_owner(owner_id: str) -> None:
    if not owner_id:
        raise ValueError("owner_id must not be empty")


def _validate_lease(lease_seconds: float) -> None:
    if not math.isfinite(lease_seconds) or lease_seconds <= 0:
        raise ValueError("lease_seconds must be finite and positive")


def _owns_live_job(
    connection: sqlite3.Connection,
    job_id: str,
    owner_id: str,
    now: float,
) -> bool:
    row = connection.execute(
        """
        SELECT 1
        FROM jobs
        JOIN worker_lease ON worker_lease.singleton = 1
        WHERE jobs.job_id = ?
          AND jobs.state = 'running'
          AND jobs.owner_id = ?
          AND jobs.claim_expires_at > ?
          AND worker_lease.owner_id = ?
          AND worker_lease.expires_at > ?
        """,
        (job_id, owner_id, now, owner_id, now),
    ).fetchone()
    return row is not None


@contextmanager
def delivery_job_context(
    store: JobStore,
    job_id: str | int,
    *,
    owner_id: str | None = None,
) -> Iterator[_DeliveryJobContext]:
    """Bind delivery receipts to the durable job executing in this context."""

    context = _DeliveryJobContext(store, str(job_id), owner_id)
    token = _delivery_job.set(context)
    try:
        yield context
    finally:
        _delivery_job.reset(token)


async def current_delivery_outcomes() -> dict[str, DeliveryOutcome]:
    context = _delivery_job.get()
    if context is None:
        return {}
    return await context.store.delivery_outcomes(context.job_id)


async def begin_current_delivery(item_keys: tuple[str, ...]) -> str | None:
    context = _delivery_job.get()
    if context is None or context.owner_id is None:
        return None
    attempt_id = await context.store.begin_delivery_attempts(
        context.job_id, item_keys, owner_id=context.owner_id
    )
    if not attempt_id:
        raise RuntimeError("durable delivery attempt could not claim job ownership")
    return attempt_id


async def record_current_delivery(
    attempt_id: str | None, results: DeliveryResults
) -> None:
    context = _delivery_job.get()
    if context is None:
        return
    if context.owner_id is None:
        for key, (outcome, delivery_id) in results.items():
            await context.store.record_delivery(
                context.job_id, outcome, item_key=key, delivery_id=delivery_id
            )
    elif not attempt_id or not await context.store.finalize_delivery_attempt(
        context.job_id, attempt_id, results, owner_id=context.owner_id
    ):
        raise RuntimeError("durable delivery attempt lost job ownership")


def current_delivery_job_id() -> str | None:
    context = _delivery_job.get()
    return context.job_id if context is not None else None


async def current_job_can_retry() -> bool:
    context = _delivery_job.get()
    return context is None or not await context.store.has_unsafe_deliveries(
        context.job_id
    )


async def prepare_current_retry(predecessor_id: str | None) -> bool:
    context = _delivery_job.get()
    if context is None or predecessor_id is None or predecessor_id == context.job_id:
        return True
    if context.owner_id is None:
        return False
    return await context.store.supersede_failed_job(
        predecessor_id, successor_id=context.job_id, owner_id=context.owner_id
    )


def mark_current_job_failed(error: BaseException) -> None:
    """Record framework-handled errors that would otherwise look successful."""

    context = _delivery_job.get()
    if context is not None and context.error is None:
        context.error = error
