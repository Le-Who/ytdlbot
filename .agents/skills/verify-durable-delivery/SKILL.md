---
name: verify-durable-delivery
description: Check durable Telegram replay safety when changing job claims, receipt reservation or finalization, recovery, retries, or classification of Telegram send results in ytdlbot.
---

# Verify durable delivery

A Telegram item that might have arrived must never become retryable. Reopening
it can upload it twice. Read the durable delivery section of CODING_STANDARDS.md
and its linked contracts. Start at the repository root in the project environment
with dotenv disabled and the test variables from tests/conftest.py.

## Compare the implementation to the model

Last sync review on 2026-12-12 used base `aceab6ef80a197eb200b16688b64999cb9ddfb01`
and the local attempt-ID and album changes. The base alone fails the
matrix. On a later change, inspect the diff from that base and the working tree.
Advance the sync commit only after reviewing the mapping at the new commit.

- In app/core/job_store.py compare `_begin_delivery_attempts_sync` to Reserve,
  `_record_delivery_sync` to RecordFailure and `_finalize_delivery_attempt_sync`
  to Finish, Reject, Confirm, Unknown and LateFailure. Check the transaction
  boundary, nullable attempt ID, live owner and lease clock. Review
  `_claim_recoverable_jobs_sync` for recovery with the same owner ID.
- In app/services/media/delivery.py compare `await_telegram_send` and
  `_deliver_unit` to Accept, Reject and Unknown. Check the GIF document path
  in app/bot/callbacks.py and the worker in app/core/drain.py. Crash leaves an
  unconfirmed reservation blocked.
- Check docs/testing/2026-12-12-delivery-and-media-review.md. Follow each
  reservation ID through video, album and GIF finalization. A delayed result
  from an earlier attempt must leave the retry pending. One stale item must
  roll back a batch. Check old v4 readers against the additive column.

## Run both checks

```sh
python -m pytest tests/core/test_receipt_transitions.py tests/core/test_job_store_transactions.py tests/media/test_telegram_responses.py tests/test_webhook_durability.py --no-cov -q
```

Use the pstack `/statechart` skill to check and read Receipt.tla with Receipt.cfg
and view.mjs from docs/testing/delivery in a fresh temporary directory. The
reference run used TLC2 2.19 from tla2tools 1.7.4. It reached 17 states
and 32 steps. Require
AtMostOnce, NoUnsafeRetry, NoFalseSuccess and ActiveReserved. A blocked send may
stay blocked forever.

If a rule breaks, replay the shortest trace against the SQLite store and
offline Telegram fixture. A real second send is a regression. If an assumed
step cannot happen in code, document the exact guard and adjust the model.
For intentional behavior changes update the model, the SQL matrix and the
contract together.

Check sensitivity in separate scratch copies. Change Unknown to finish as
failed, then separately make
Finish accept a previous ID by replacing `source = "current"` with `TRUE`.
Expect both to break AtMostOnce. Restore and rerun the original. Never send a
real upload for this check.
