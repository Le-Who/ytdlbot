# Delivery and media review, 12 December 2026

**Batching SQLite receipts sped up albums and recovery.** In the offline
ten-photo test, a job with cached file IDs ran 2.99× faster. A cold job
including file creation improved by 1.06×. Timing just the delivery stage
gave 16.47 ms, down from 97.65 ms. Single-photo timings overlapped.
A delayed failure from an older attempt can no longer make an active retry
eligible for another send.

The starting point was the uncommitted tree from the [first review](2026-12-12-performance-and-invariants.md)
on `aceab6ef80a197eb200b16688b64999cb9ddfb01`. It already contained the FIFO
indexes, wake-up signal, expiry heap and buffered writes. No earlier gain
counts toward the numbers below. Python source under `app/` went from
25,689 to 25,421 lines, down 268 (1.04%). Tests went from 41,366 to 41,806.
Counts include untracked Python files and use `bytes.splitlines()`.
Halving the application would require removing another 12,577 lines.
The [lifecycle inventory](2026-11-13-state-machines.md#lifecycle-inventory)
lists many distinct behaviors that a further reduction would have to preserve.

## How much is repeated?

An exact-match scan covered all 84 application files. It ignored comments,
whitespace between tokens and indentation, then marked the tokens in each
repeat of an 80-token sequence. Overlaps counted once at each later position.
It marked 568 of 130,984 tokens (0.43%). A second scan compared function
bodies spanning five or more lines using the Python syntax tree, excluding
leading docstrings. It found four matching pairs of five to six lines each.
The longest token match included provider initialization and eligibility
checks.

These tests miss shorter fragments, renamed variables and different ways of
implementing the same behavior. The slideshow paths illustrate the limitation.
They shared enough behavior to consolidate even though the two versions
scored the same 0.43%. The scan gives no upper bound on removable code.
The revised code keeps provider-specific adapters, legacy callbacks, worker
recovery, resource limits and rollback behavior. This review found no basis for
a 50% cut that would preserve those contracts.

## Measurements

Windows, Intel Core i5-13500H, 16 logical processors available to Python,
Python 3.12.14 and SQLite 3.53.1. Other processes were active. All deliveries
used a fake Telegram endpoint. No public providers, production accounts or
production databases were used. Ranges below are observed minima and maxima.
The sample counts do not support estimates of production tail latency.

### Two new jobs from admission to completion

Seven alternating pairs compared the full application snapshots. A preflight
pair was discarded. Each process initialized a fresh SQLite database, an
in-memory cache and a pipeline. Timing started before accepting an update,
included claiming it, delivering ten ordered photos and completing the job,
and ended after the completion commit. A second update used the same media
with new receipts and warm Telegram file IDs.

| Job | Starting median ms (range) | Revised median ms (range) | Ratio |
| --- | ---: | ---: | ---: |
| Cold, ten files | 610.08 (603.09–646.73) | 576.86 (526.69–614.01) | 1.06× |
| Warm, ten file IDs | 89.26 (83.79–123.49) | 29.88 (24.83–33.23) | 2.99× |

Every pair improved, although cold timing ranges overlap. The fixture checked
ten distinct 64 KiB payloads on disk, the order of both sends and all 20
database confirmations. One provider call and 20 probe or download requests
sufficed for the two jobs. After each job all responses were closed, no files
or leases remained and the reserved-byte count was zero.

The provider, HTTP client and Telegram bot were in-process fixtures. A byte
comparison replaced ffprobe on synthetic payloads. No transcoding was needed.
The harness called the store and pipeline directly. It excluded webhook
handling, queue delays, network latency and independent Telegram verification.

In a separate instrumented pair, the revised cold job took 530.26 ms. The 40
outermost media lease lock scopes consumed 434.15 ms, including the work
inside them. The starting job recorded 416.76 ms there out of 557.91 ms.
Both versions synchronized lock files 50 times. The lease protocol protects
files during conversion, delivery and cleanup by other processes. It remains
in place. The costs on another filesystem can differ substantially.

### Durable delivery

Seven pairs alternated which version ran first. Each process warmed up on a
ten-photo job. The measured operation was a complete `TelegramDelivery.deliver`
call under a live claim, with real SQLite WAL and an in-process bot that checked
the input URLs and returned sequential message IDs. The lease clock advanced
only at reclaim. This setup excludes lease expiry under load. New calls
checked all message IDs in SQLite. Recovery reclaimed the same job and required every item in order
with no second upload. Both cases excluded job admission, extraction, downloads,
transformation and network latency.

| Case | Starting median ms (range) | Revised median ms (range) | Connections before and after |
| --- | ---: | ---: | ---: |
| One new item | 15.89 (12.19–22.12) | 13.77 (12.13–17.31) | 3 → 3 |
| Recover one | 3.09 (2.45–5.20) | 3.68 (2.37–12.37) | 1 → 1 |
| Ten new items | 97.65 (82.67–138.16) | 16.47 (12.36–18.63) | 21 → 3 |
| Recover ten | 30.90 (17.36–37.87) | 3.35 (2.40–4.27) | 10 → 1 |
| 250 new items, 25 albums | 6,395.46 (3,316.82–13,087.00) | 344.20 (319.91–463.60) | 525 → 51 |
| Recover those 250 | 9,080.87 (7,676.67–10,578.69) | 3.43 (3.07–9.11) | 250 → 1 |

For N new items in G Telegram sends, reads, reservations and result writes
previously opened 2N + G connections. One snapshot of the job and two writes
per send now cost 1 + 2G. The reservation still checks every key again under
the write lock. A competing worker cannot use an old snapshot to bypass that
check. The snapshot needs memory proportional to the job's receipt count.
The original ten-item run spent a median 99.3% of its time awaiting store
operations. A real Telegram upload adds a separate cost.

**The large recovery timing depends heavily on database history and load.**
In a second seven-pair experiment the fixture inserted 250 confirmed receipts
in one transaction before timing recovery. With the normal operation-scoped
connections, the median fell from 554.76 ms (457.13–689.56) to 3.24 ms
(3.02–4.75), a 171.4× speedup. With an extra SQLite connection held open, it fell
from 360.17 ms (244.07–406.93) to 12.43 ms (10.27–15.08), a 29.0× speedup.
Both variants asserted exactly 250 versus one connection during delivery.
The extra-connection variant always ran first. Its count query finished before
timing began. Holding it open avoids a last-connection close during delivery.
The two controls do not isolate the cause of the much higher starting times
immediately after hundreds of writes.
Use the counts to predict scaling. A 250-item replay is a stress case.
These results cannot establish a whole-bot speedup.

### Resolution, cache and transfers

| Workload | Finding |
| --- | --- |
| 50 `MediaPipeline.resolve` calls per trial, 24 video and 6 audio formats | Seven alternating pairs after warm-up measured 225.59 ms (205.96–278.56) → 80.67 ms (74.18–137.62), or 2.80× for the isolated change. Seven more pairs on the complete snapshots measured 200.85 ms (194.48–210.12) → 67.06 ms (65.99–68.71), or 3.00×. The extractor was a fixture. The 144 ordered candidates matched. Creating each immutable source once per format reduced source construction from 288 to 30 calls per resolution. |
| File ID hit, redis-py against a local RESP3 fixture, only the cache module varied | Each batch of 256 hits used 256 `GETEX` commands in place of 256 `GET` and 256 `EXPIRE`. Across 64 cached audio requests, command counts fell from 384 to 256. Both the pipeline and sender still check the ID. Two runs of seven pairs had overlapping timing ranges. |
| Materialize 8 MiB using an offline response | With 8,192 fragments of 1 KiB, separate profiles counted 24,591 → 8,207 scheduled timers. The writer now shares one deadline while each read retains a first-byte or stall limit. Nine paired trials per size checked bytes, requests, disk accounting and cleanup. Timings overlapped at 1 KiB, 16 KiB and 1 MiB. An earlier run stopped before producing the 1 MiB result. |

## Replay safety

The [model](delivery/Receipt.tla) covers one logical item under a durable worker.
It separates Telegram acceptance from local confirmation. At most one send can
be active. A definite rejection means that attempt had zero acceptances.
A fresh attempt ID differs from every earlier ID. The model abstracts IDs to
current and previous. Once an attempt is rejected, its failure callback may
arrive again on any later active send. The counter stops at two acceptances,
which suffices to expose a first duplicate.

The inductive invariant is the following set of allowed triples. Either value
of `priorFailure` is safe in every row.

| Receipt | Active attempt | Acceptance count |
| --- | --- | --- |
| Absent or failed | Idle | 0 |
| Pending | Sending | 0 |
| Pending | Received | 1 |
| Pending after interruption or uncertain | Idle | 0 or 1 |
| Success | Idle | 1 |

Initially the first row holds. Reserve enters the second row. Accept advances
to the third. Reject returns the second row to the first and enables late
failures. Confirm advances only the third row to the last. Crash and Unknown
move either active row to the fourth without changing the count. RecordFailure
preserves the first row. LateFailure cannot match the current ID, so it leaves
every field unchanged. Stop preserves the blocked rows. These cases cover
`Next`. Induction on trace length gives at most one acceptance, no retry after
acceptance, exactly one acceptance for a success and a pending receipt for
every active operation.

TLC2 2.19 from tla2tools 1.7.4 checked 17 reachable states and 32 steps.
All four invariants and the deadlock check passed. The view merges states with the same visible
outcome and omits 14 steps within a chart state, including rejected callbacks.

```mermaid
---
title: "One durable Telegram item"
---
stateDiagram-v2
  s0: New
  s1: Retry allowed
  s2: Send reserved
  s3: Interrupted send
  s4: Outcome unknown
  s5: Telegram accepted
  s6: Confirmed
  [*] --> s0
  s0 --> s1: record known failure
  s0 --> s2: reserve before upload
  s1 --> s2: reserve before upload
  s2 --> s3: lose worker
  s2 --> s4: cannot confirm
  s2 --> s5: Telegram accepts
  s2 --> s1: definite rejection
  s5 --> s3: lose worker
  s5 --> s6: save receipt
  s5 --> s4: cannot confirm
```

### Counterexamples and implementation checks

- **Old failure completes a newer attempt.** Reserve A, reject A, reserve B,
  then repeat A's failure. The starting store allowed another reservation.
  If B had been accepted, a crash followed by worker replacement allowed a
  duplicate. Replaying that sequence against SQLite with a simulated remote
  recipient gave two acceptances before the change and one afterward. The
  replay demonstrates a store-level counterexample. Its production incidence
  is unknown.
- **Mutation checks.** In a scratch model, accepting a previous ID broke all
  four rules. The shortest violations took four steps for ActiveReserved,
  five for NoUnsafeRetry, eight for AtMostOnce and nine for NoFalseSuccess.
  Treating an unreadable reply as failed instead broke the three acceptance
  rules in three, five and six steps respectively. The unmodified model
  passed again. Losing a confirmation can still leave an item blocked forever.
- **SQLite and senders.** [JobStore](../../app/core/job_store.py) uses
  `BEGIN IMMEDIATE` and checks the live job, worker, item, pending status and
  attempt ID. [Album delivery](../../app/services/media/delivery.py) and
  [GIF documents](../../app/bot/callbacks.py) carry that ID across the send.
  A stale result updates zero rows. A mixed batch raises and rolls back.
  A crash before commit can leave a whole group uncertain. A human may have
  to reconcile it.
- **Finite checks.** The [receipt tests](../../tests/core/test_receipt_transitions.py)
  cover 66 single-item transitions, all three late outcomes and a mixed-ID
  write. An offline replay checked all 125 ordered triples of absent, failed,
  pending, uncertain and successful items. Across two delivery passes each,
  exactly the expected 150 items were sent once. Two rollback exercises used
  six receipts and schema v4, alternating the revised worker with either
  the initial checkout or the committed version. Both passed
  `PRAGMA integrity_check` and preserved blocked items.
- **Concurrent calls.** Four independent store instances reached a thread
  barrier before opening their SQLite connections. In 20 races to reserve
  overlapping pairs, one request per race won both keys. The losers left no
  partial rows. After a definite rejection and retry, three stale rejections
  raced the current success in each round. Only that success committed, for
  40 confirmed items. Reusing a worker name after two lease changes also
  blocked a previous callback. This exercises a finite set of schedules.

The proof applies to the model. The Python evidence samples implementations
of its actions. It assumes fresh IDs, correct classification of remote errors,
and a functioning SQLite store. It excludes arbitrary client exceptions,
polling retry tokens, external sends, UUID collisions, clock jumps, arbitrary
schedules and simultaneous old and new workers. It does not guarantee eventual
delivery, cover every program invariant or establish a production failure rate.

### Album partitioning

For an ordered run of compatible items, each split consumes ten elements
unless eleven remain. Eleven split into nine and two. For any run longer
than ten, the suffix has at least two elements and is strictly shorter.
Induction on the length therefore gives a partition into consecutive groups
of two to ten for lengths above one. A singleton stays a single send.
Flushing at a change of media family, and sending each animation separately,
preserves order. Filtering out non-retryable items before grouping preserves
the relative order of all remaining items.

An offline oracle checked order, the ten-item limit and compatible media
kinds on all 97,656 sequences of length zero through seven over photo,
video, audio, document and animation. It also checked the minimum group
count and absence of singletons in 3,996 uniform runs of lengths 2–1,000
for the four album-compatible kinds.

## Additional counterexamples

In temporary directories, the same 23 regression cases failed against the
starting snapshot and passed against the revised one. They comprise 12 runtime
cases, four cache cases, three pipeline cases and four slideshow cases. The
Redis fake included both versions' expiry APIs. These cases were selected
because they exposed failures. They measure correction of those faults and
cannot estimate a change in the frequency of real incidents.

| Initial behavior | Correction and evidence |
| --- | --- |
| Reading a cache entry could renew a replacement. Deleting corrupt JSON or an expired URL could erase a valid replacement. An unknown Telegram kind survived decoding. | Atomic read and expiry, conditional deletion by value, and typed media kinds. Four [cache regressions](../../tests/core/test_media_cache.py) failed on the starting code. |
| Album selection lost per-item headers when two URLs matched. A fallback could publish metadata for the rejected candidate. A silent MP4 could require its source's audio codec. | Use the selected source position, completed candidate and output audio policy. Three [pipeline regressions](../../tests/media/test_pipeline.py) reproduced these failures. A separate yt-dlp matrix returned identical serialized output for 832 candidates across 384 combinations of route, language, original track, format, kind, edge and URL. |
| A single unsolicited HTTP 206 could be a fragment. A response exceeding the size limit could terminate as a successful download. | Validate the full range and abort all three HTTP stream types on overflow. An oracle checked 2,940 combinations of offsets, totals, body lengths and encodings. Exactly six complete, identity-encoded bodies passed. See [transport](../../tests/media/test_transport.py) and [stream lifetime](../../tests/test_download_stream_lifecycle.py). |
| A nonfinite lease, invalid container, failed file removal, repeated cancellation or a 1 MiB stderr line could strand resources or stop progress. | Validate before reserving, release the budget even on cleanup errors, join owned work and drain overlong lines. A line longer than the stream reader limit can lose diagnostic text. The [process regression](../../tests/core/test_process_supervisor.py) checks that later output is read. |
| Cancelled private conversions leaked the final video. TikWM images and audio remained on disk. A directory name in an ancestor could trigger unrelated deletion. Cached Cobalt items became dictionaries. | The [slideshow callbacks](../../tests/test_slideshow_callbacks.py) share typed provider decoding and cleanup. The [cleanup tests](../../tests/test_slideshow_service.py) preserve neighboring files. |

## Verification on the revised tree

The full offline run on Windows passed **2,133 tests and 122 subtests** in
700.74 seconds. Coverage with branch measurement enabled was **78.44%**
across the configured application, scripts and tools. The release acceptance
gate ran within this suite. Two POSIX process-group tests and one Unix
executable-bit test skipped on Windows. The default configuration excluded
five integration cases requiring real binaries. Warnings included one
Starlette test-client deprecation and two curl-cffi event-loop notices.

Ruff lint and formatting passed on 207 files. Mypy checked all 84 application
files against Linux and Windows settings. The code-comment check passed with
zero allowances. The updated durable verification procedure passed its
validation check. A second review of the measurements used the same model
family. The scripts and raw samples are available for independent checks.

An early focused run hit two drain-test deadlines. Both passed immediately
in isolation with no code changes and again in the full suite. The first
integrated run caught a regression in the yt-dlp source helper. The refactor
required an explicit proxy even for callers using the direct route. Restoring
the optional argument preserved the old two-argument call. The same 110
provider, race and range tests passed, followed by the full run above.

The checks did not use production volumes, real provider credentials, a live
Redis instance or real Telegram sends. Deployment still requires a Redis
server with `GETEX` and an initial SQLite write to add the nullable attempt
column. See the [rollback and receipt contract](../deployment.md#durable-inbox-drain-and-restart-behavior).

## Reproduction

Use the [isolated test environment](../../README.md#testing). Run the
[durable verification procedure](../../.agents/skills/verify-durable-delivery/SKILL.md)
and the full offline suite with `python -m pytest tests -ra --tb=short --durations=15`.
From the project root, with pstack installed, run the model in a fresh directory.

```powershell
$skill = "$HOME/.codex/skills/pstack/skills/statechart/scripts/statechart.ts"
$run = Join-Path $env:TEMP ([guid]::NewGuid().ToString())
Copy-Item -LiteralPath docs/testing/delivery -Destination $run -Recurse
node $skill "$run/Receipt.tla" --config "$run/Receipt.cfg" --view "$run/view.mjs" --out "$run/chart"
```

The local evidence bundle contains the starting source, workload scripts,
paired samples, model reports, mutation paths and rollback checks. The full
[controlled live protocol](../acceptance.md#controlled-task-14-run) requires
separate authorization.
