# Performance and invariant review, 12 December 2026

This report records the first review. The [follow-up review](2026-12-12-delivery-and-media-review.md)
uses that working tree as its baseline, resolves the delayed callback counterexample
and updates the receipt model. The counts and model diagram below describe the
first review.

The working tree was compared with `aceab6ef80a197eb200b16688b64999cb9ddfb01` on Windows
11, Intel Core i5-13500H, Python 3.12.14, SQLite 3.53.1 and cachetools 7.2.0. The
largest measured improvement was a **132.3× faster internal cache write batch**. Public
cache writes improved 9.04×. The local webhook-to-handler median fell from 148.40 to
10.12 ms. No measurement establishes a 100× improvement in whole-bot throughput,
delivery latency or reliability.

The application shrank from 26,123 to 25,689 physical Python lines, down 434 lines or
1.66%. The count uses `bytes.splitlines()` on every `app/**/*.py` file, including the
new shared writer, tests excluded. The tests grew from 40,661 to 41,366 lines. Most
savings came from consolidating materialization and retry flow, single and group
sending, transaction management, cache expiry and four legacy stream writers. There is
no evidence that half the remaining code can be removed safely while retaining all
providers, compatibility paths, release tooling and safeguards.

## Workloads and measurements

All times below are elapsed milliseconds. Ratios divide the original median by the
candidate median. Measurements used the same local Python environment, fake credentials,
disabled dotenv, fresh temporary databases or files, and assertions on results. No live
provider, Telegram, Redis, FFmpeg performance or production traffic was involved.
Background CPU and disk activity varied. Treat these as local measurements. Small-sample
tails are descriptive only.

### Admission, recovery and retention

Six paired runs alternated which version ran first. The client posted through HTTPX ASGI
to the FastAPI webhook with an allowing limiter and a recording handler. Each run warmed
up once and then submitted five requests at 0, 50, 100, 150 and 200 ms after the worker
went idle. The baseline used its 250 ms poll. The candidate also wakes on local commits.
Each request had to return HTTP 200, deliver its exact payload once to the handler and
reach completed state. The timing stops before any actual media work.

| Operation | Original median | Candidate median | Original p95 | Candidate p95 |
| --- | ---: | ---: | ---: | ---: |
| HTTP acknowledgement | 6.60 | 6.01 | 13.33 | 15.45 |
| Request to handler | 148.40 | 10.12 | 268.58 | 22.25 |
| Request through completion and next idle | 161.37 | 20.28 | 287.39 | 38.42 |
| Claim at 100 completed and 20 waiting | 8.48 | 3.71 | 50.96 | 9.58 |
| Claim at 100,000 completed and 10,000 waiting | 22.22 | 9.07 | 29.00 | 45.46 |

Claim measurements used fresh databases, one warm-up and five timed claims per run.
Every claim checked FIFO, payload and running state and then completed it. At the larger
backlog, checking for expired payloads when none were due went from 48.92 to 3.52 ms
median over six checks. Actual deletion costs are outside that timing. A separate
six-pair run under concurrent test load measured 156.75 to 9.51 ms for dispatch and
21.83 to 9.08 ms for the large claim. In that run claim p95 went from 32.22 to 23.81 ms.
**The tail result for claims varied in direction.** The data do not support a
tail-latency or acknowledgement improvement claim.

With the same large fixture, the query plan stopped using a temporary sort for FIFO
selection. Instrumenting SQLite with a progress interval of one in a separate run
counted 350,167 to 375 callbacks during a claim and 600,183 to 136 during a no-op expiry
check. Elapsed timings come from separate runs without instrumentation. Ordered partial
indexes make the example cheap because the first queued job is eligible and no terminal
payloads are due. They add index maintenance to writes. Connection setup, locks and
commits still contribute to elapsed latency.

**First-open cost.** A separate exercise copied a populated v4 database with 100,000
completed and 10,000 accepted records. In six pairs, alternating version order, baseline
initialization took 26.91 ms median and building the two indexes took the candidate to
153.69 ms median (104.74–1,663.61 ms). Reopening the indexed copy took 6.16 ms median
with a warm filesystem cache. The database file grew from 13,537,280 to 15,757,312
bytes, an increase of 2.12 MiB. Each copy retained all 110,000 jobs and passed SQLite's
quick check. Filesystem caching and variable load preclude a startup budget prediction
for the production volume.

### In-process cache

Seven alternating trials per version followed a profiled warm-up. Each timed batch ran
2,048 operations with `PYTHONHASHSEED=0`. Entries were prefilled before the timed
section. The file case uses an eviction callback that records names in memory. Bounds in
parentheses are observed minima and maxima.

| Operation | Original ms | Candidate ms | Ratio |
| --- | ---: | ---: | ---: |
| Internal media cache insertion at capacity 2,048 | 1,605 (1,331–1,768) | 12.13 (9.29–16.64) | 132.3× |
| Public `put_delivery` at capacity 2,048 | 1,862 (1,754–2,046) | 206.08 (179–256) | 9.04× |
| Public `get_delivery` hits | 264 (218–321) | 244 (220–312) | Inconclusive |
| File insertion and eviction at capacity 30 | 225.66 (191–231) | 59.86 (58–74) | 3.77× |
| Renewing 2,048 active local leases | 469.12 (433–532) | 13.56 (11–18) | 34.58× |

The old insertion profile made 4,194,304 calls to the minimum-selection key. The new
heap keeps a deadline for each active key. On replacement the map points to a fresh
deadline object. Pruning discards mismatched objects at the heap head before considering
the first live one. Since every active entry still has a heap record, the first live
head has the smallest deadline and original insertion rank. Rebuilding from the map when
stale entries exceed the live count preserves this order and bounds retained records.
The common insert is logarithmic, with occasional linear compaction.

### Local media transfer

Nine paired trials followed a warm-up per case. A fake response supplied the same 8 MiB
payload to both versions. The primary path included local transport validation, disk
reservation, writing and lease creation. The legacy case used the Pinterest native
service and a fake session. Every output was compared byte for byte. Primary transport
also checked response closure, byte and reservation accounting, and cleanup. There was
no transformation or Telegram upload.

| Path and fragment size | Original median | Candidate median | Thread dispatches per transfer |
| --- | ---: | ---: | ---: |
| Primary, 512 × 16 KiB | 50.33 | 14.79 | 512 → 9 |
| Primary, 8 × 1 MiB | 7.08 | 7.14 | 8 → 9 |
| Pinterest, 512 × 16 KiB | 87.44 | 7.25 | 512 → 9 |

The buffer coalesces up to 1 MiB or 128 nonempty small fragments per active writer.
Large chunks go directly to the disk worker. The extra dispatch closes the file. The 1
MiB control showed no speedup. Pinterest file opens fell from 512 to one. Buffering adds
memory per concurrent writer and may postpone detection of a write error until flush.
Timings depend on network fragmentation in real use.

## Invariants, counterexamples and coverage limits

The [lifecycle inventory](2026-11-13-state-machines.md#lifecycle-inventory) describes
the existing application boundaries. This review follows work from URL parsing to
durable completion and concentrates on the following implicit assumptions. Each entry
identifies its kind of evidence. The test suite is a regression check for the other
inventory entries. There is no claim that all program paths or interleavings have been
enumerated.

| Boundary | Required behavior and finding | Evidence and limits |
| --- | --- | --- |
| Routing and request identity | Host aliases match exact hosts or dot-separated subdomains. Hostnames in query strings and lookalike names previously influenced dispatch, cookies and provider options. TikTok photo markers belong in the path. | URL helper, message, cookie and TikTok tests. The hostname helper classifies providers. The separate transport policy still validates destinations. |
| Clips | Times are finite, nonnegative and ordered. Unit components appear once each in hour, minute, second order. Zero seconds is valid. Malformed decimals and the Unicode long s must fail with a typed error. | Model tests exercise zero, uppercase units, reversed order, repeated units and invalid inputs. No claim about every Unicode URL. |
| Provider choice | A live-stream error cannot turn into an empty format list. Losing provider and delayed retry tasks must settle before returning. | Format listing, race, proxy and process tests with local fixtures. Provider availability and live latency remain unknown. |
| Admission and wake-up | Acknowledging a new update requires commit. Clearing the wake event before querying ensures a concurrent commit is either visible in the query or leaves the event set. | Webhook and drain tests exercise ordinary and evidence intake. A lost signal, different process or interrupted caller may still wait for the next poll. The database remains authoritative. |
| Lease ownership | A worker waiting for the write lock can lose its lease. A pre-lock clock sample permitted stale operations. Non-finite durations can strand claims. | Delayed writer, finite duration, reclaim and rollback cases. Persistent leases still depend on a well-behaved wall clock. |
| FIFO and retention | Exclude live running jobs, blocked job-level receipts and withdrawn evidence. Retain failed payloads needed for retry. Use update ID to break time ties. | A cross-product of 5 states, 4 claim deadlines, 4 outcomes, 4 evidence states, 3 retention deadlines and 2 receipt scopes gave 1,920 rows. Each version matched a separate oracle for 396 ordered claims in batches of 17 and 448 removals in batches of 23. Long prefixes of ineligible jobs can still require scanning. |
| Shared work | A new producer cannot replace one still releasing its result. A cancelled subscriber cannot free a file still in use. | The bounded schedule test below uses real files and reservations with fake transport. It omits other event loops, thread interleavings and arbitrary scheduler delays. |
| Stream lifetime | Validate byte limits before writing each chunk, join writes before closing and release partials on error. Four legacy writers now share length and cleanup logic. | 4,125 cases crossed three fragments of length 0–4, three encodings and eleven length headers with a 5-byte cap. All 1,248 accepted bodies matched exactly. All 2,877 rejected cases left no partial and preserved a neighboring file. Compressed wire lengths do not bound decoded size. |
| Cache ownership | Only the final alias releases a path. Enumerating values changed LRU order. Expiring two aliases could notify twice. | A reference LRU model exercised 35,478 transitions over 1,971 abstract states, capacities 1–3, four keys and two files. This assumes hashable file paths. |
| Cache eviction and leases | The live deadline with earliest expiry wins, with insertion order breaking ties. A renewal invalidates the previous heap entry. Local TTL overrides must expire independently. | 11,924 expiry transitions over 542 reference states at capacities 1 and 2, plus 200,000 seeded operations. Both cache checks explore one prefix per abstract state, so hidden histories may differ. Local mutation assumes one event loop. |
| Cached media | Reject a mismatched identity, variant, Telegram type or item index before using an entry. Keep valid v1 records readable. | Typed decoding, cache and pipeline tests and 144 cross-version reads in both directions. No live Redis server was used. |
| Delivery and retry | Detect duplicate item indexes before sending. Only retry known failures. An optional GIF cache failure after a send must not turn success into a replay. | SQLite matrix, installed-client tests, individual and album delivery tests, and the model below. |
| Shutdown and release | Checkpoint or finish owned work before resources are freed. The previous worker must read the same durable schema. | Offline drain, lifecycle, process and release tests plus a real SQLite rollback. Windows does not cover POSIX process-group or executable-bit semantics. |

### Cancellation schedules

Three equivalent clients enter in order A, B, C. Each can leave after its own entry. A
seventh event releases metadata publication. The generator required A first and allowed
32 event-loop turns between events. It checked all 90 resulting orders with cooperative
cancellation and the same 90 with publication returning late after cancellation. Both
versions passed all cooperative cases. Late results leaked files or reservations and
overlapped new work in 16 of 90 schedules. Two of those also violated sharing. Both
candidate runs had zero failures.

For example, let A and B subscribe, cancel both, start and cancel C, then allow
publication. The original task could finish after its entry had already disappeared. The
revised group retains the key with zero subscribers while joining the task and releasing
a late result. A newcomer waits for retirement. During ordinary use, increments and
decrements are synchronous on the owning event loop. Only the transition from one to
zero subscribers can start retirement. A bounded timeout still cannot forcibly stop an
uncooperative disk thread or third-party coroutine.

## Delivery safety

For each logical item within a durable job, a confirmed or possibly accepted upload must
block automatic replay. The user-visible risk is a duplicate message. The cost of the
conservative rule is a missing message if a worker dies after reservation and before
sending, or Telegram never receives an upload whose response cannot be read.

### What the model proves

[Receipt.tla](delivery/Receipt.tla) separates accepting an upload remotely from
persisting success locally. TLA+ and TLC fit this question because changing the order of
crash, acceptance and persistence changes what can be retried. The finite model tracks
one item, one active attempt and an acceptance count up to two. Two is enough to expose
the first duplicate. An attempt has one final result. A definitive rejection guarantees
zero remote acceptances for that attempt. Retries after known failures may repeat
indefinitely.

The inductive argument uses a stronger assertion than the three safety properties. Every
reachable state is in one of these classes.

| Local receipt | Attempt | External acceptances |
| --- | --- | --- |
| Absent or failed | Idle | 0 |
| Pending | Sending | 0 |
| Pending | Received | 1 |
| Pending after interruption, or uncertain | Idle | 0 or 1 |
| Success | Idle | 1 |

The initial state is in the first row. Reserve takes the first row to the second. An
ownerless failure stays in the first. Reject returns the second row to the first, while
Accept takes it to the third. Confirm takes only the third row to the fifth. Crash and
Unknown take the second or third row to the fourth without changing the count. Stop
preserves the fourth and fifth rows. These are all model transitions, so induction on
the trace length gives at most one acceptance, no retry after acceptance and one
acceptance for every success. Stop allows a blocked item to remain blocked indefinitely.
Eventual delivery is outside the claim.

TLC 1.7.4 explored 9 states and 16 transitions. All three invariants passed. The chart
merges states with the same visible status and hides six self-loops.

```mermaid
stateDiagram-v2
  [*] --> New
  New --> Retryable: known failure
  New --> Reserved: reserve
  Retryable --> Reserved: reserve
  Reserved --> Retryable: definite rejection
  Reserved --> Interrupted: lose worker
  Reserved --> Uncertain: cannot confirm
  Reserved --> Accepted: Telegram accepts
  Accepted --> Interrupted: lose worker
  Accepted --> Confirmed: save receipt
  Accepted --> Uncertain: cannot confirm
```

Two temporary mutations broke all three properties. Allowing an ownerless failure to
overwrite a stranded reservation produced 17 states and 36 transitions. The shortest
duplicate took six steps, namely reserve, accept, crash, record failure, reserve again,
accept again. Recording an unreadable response as failed produced 14 states and 30
transitions. The shortest duplicate took five steps, namely reserve, accept, lose
confirmation, reserve again, accept again. Restoring the original model passed again.

### Connection to the code

- [JobStore](../../app/core/job_store.py) serializes writes with `BEGIN IMMEDIATE`. Each reservation reads all item keys and updates them in the same transaction. Pending means `uncertain` with `finalized=0`. A worker needs the live claim and matching reservation to finalize. The lease check uses a single clock sample taken after acquiring the write lock. It does not extend the lease through network I/O.
- [Delivery](../../app/services/media/delivery.py) reserves before starting the send. A successful response may precede a local crash. Classified disconnects, invalid response bodies and missing results preserve uncertainty. Explicit rejection and rate limiting can remain retryable. [GIF documents](../../app/bot/callbacks.py) share the response classifier. Generic failures outside this classification still require care when changing the Telegram client.
- The [SQL matrix](../../tests/core/test_receipt_transitions.py) checks six initial states against eleven operations each, with both current and previous owners. Six of 66 transitions failed on the original implementation. The revised implementation passed all 66. Four scratch faults were detected individually, covering overwriting a terminal row, accepting a foreign finalizer, skipping ownership checks and reopening success.
- The [offline client tests](../../tests/media/test_telegram_responses.py) use the installed Telegram library with HTTP 200 bodies that are truncated, lack a result, have a null result or contain an out-of-range timestamp. Video, album and GIF each made exactly one request across two workers in all 12 cases. The fixture witnesses request count. It cannot establish whether Telegram received anything.
- A SQLite rollback exercise opened one temporary database using the baseline, candidate and baseline in turn. The old worker skipped the successful and pending items, permitted the failed item, completed the job and passed `PRAGMA integrity_check`. The two added partial indexes are additive on schema v4. Creating them for the first time costs startup time and disk space.

**API counterexample at the first review, now fixed.** Within a single live claim, reserve A, finalize A as
failed, then reserve B with the same item key. A delayed duplicate failure callback for
A can now finalize B. The store has no per-attempt generation to distinguish the two. No
current sender was found issuing a second finalization for A. The model assumes one
finalization per attempt. Introducing asynchronous completion callbacks would require an
attempt identifier checked at finalization. The separate case of reusing an owner ID
after reclaim now seals its abandoned reservation before that owner can finalize it.

This proof covers the model only. The correspondence to Python is supported by source
review, mutation checks and real SQLite transitions. The model omits simultaneous
processes, clock drift, polling tokens, compound album outcomes, arbitrary client errors
and remote deduplication. It gives no exactly-once delivery guarantee.

## Verification and reproduction

The final collection had 2,107 offline tests. Across disjoint groups, **2,104
passed and three were skipped on Windows**. Five opt-in integrations were deselected.
The test groups are recorded separately because the first full run began before
the last changes.

| Group | Result |
| --- | --- |
| Final run excluding deployment and the release aggregate file | 1,971 passed, 2 POSIX process-group skips, 122 subtests passed, 77.50% measured coverage against a 60% floor |
| Offline release aggregate file on the revised implementation | 36 passed, including the nested release-critical checks |
| Unchanged deployment suite from the full run | 97 passed, 1 POSIX executable-bit skip |

The initial full candidate run passed 2,078 tests. Only its deployment group is
counted above. The baseline run had two timeouts during concurrent transfers and
callback cancellation. Both passed on an isolated baseline repeat. These results
do not establish a change in the frequency of flaky tests. The final run retained
a Starlette test-client deprecation warning and two curl_cffi Windows event-loop
warnings. Ruff, formatting of changed files, the code-comment check, whitespace
checks and mypy for both Linux and Windows passed.

The [project verification skill](../../.agents/skills/verify-durable-delivery/SKILL.md)
records the sync point, covered functions and mutation check. From the checkout root,
use the project environment and disable dotenv loading as described in [the test
setup](../../README.md#testing). Run the focused check, release gate and offline suite.

```sh
python -m pytest tests/core/test_receipt_transitions.py tests/core/test_job_store_transactions.py tests/media/test_telegram_responses.py tests/test_webhook_durability.py --no-cov -q
python -m pytest tests/acceptance/test_media_release.py --no-cov -q
python -m pytest tests -q
```

For the formal check use the pstack `/statechart` skill on a fresh copy of [the model
directory](delivery/) with the provided configuration and view. Alternatively, with TLC
1.7.4 on the Java classpath, run `java tlc2.TLC -config Receipt.cfg Receipt.tla` from
the copy. The rendered chart is a projection. TLC checks the underlying states.

The benchmark scripts, raw timing samples, traces, negative controls, decision log and
rendered counterexamples are local review artifacts. They use offline fixtures and are
separate from CI and the [controlled production
protocol](../acceptance.md#controlled-task-14-run). Rerun before extrapolating to a
different Python version, operating system, storage device, traffic mix or cache
capacity.
