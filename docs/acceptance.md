# Media release acceptance

Acceptance has two deliberately separate layers:

1. **Offline release contracts** are deterministic and run in CI without calling
   public media providers.
2. **Controlled live evidence** is opt-in and runs from the production VPS.
   Record bounded troubleshooting checks separately from Task 14 delivery and
   statistical acceptance; each claim must stay within its measured scope.

Passing the offline suite means that the implemented contracts work against local
fixtures and fakes. It does not prove that YouTube or any external provider works
from the current production IP.

## Offline acceptance

The [delivery and media review](testing/2026-12-12-delivery-and-media-review.md)
covers the current SQLite transitions, late completions, rollback and bounded
model for one durable item. The [earlier review](testing/2026-12-12-performance-and-invariants.md)
covers the Telegram response fixtures and cancellation schedules.

Run the aggregate gate with:

```sh
python -m pytest tests/acceptance/test_media_release.py --no-cov -q
```

The aggregate test executes existing release-critical behavior rather than
copying its assertions:

| Contract | Existing behavioral regression |
|---|---|
| Equivalent provider race | a valid second provider wins without waiting for a hung first provider |
| File-ID cache bypass | a cached Telegram `file_id` is delivered before resolver or transport work |
| Cache schema/equivalence | output kind, quality, clip, audio, auth, album order, and schema version remain isolated |
| Cancellation | a cancelled queue waiter returns its slot and leaves the queue reusable |
| Cancellation cleanup | race losers, HTTP streams, subprocess trees, leases, sockets, and partial files are bounded and released |
| Delivery boundaries | confined shared-volume paths use Local Bot API path delivery; external paths use streaming multipart |
| Shared topology | bot and Local Bot API share only the named media volume, while durable state remains bot-only |
| Local Bot API limit | the degraded cloud profile uses the exact decimal byte boundary before opening or sending |
| Readiness | release, 2,000 MB policy, durable store, and required Local Bot API state are exposed |
| Durable admission/recovery | Telegram update IDs deduplicate; checkpointed and failed jobs recover without replaying successful or uncertain sends |
| Scoped evidence cancellation | the adapter targets its own authenticated update, waits for owner cleanup, preserves partial receipts, and leaves unrelated work running |
| Deploy rollback | readiness failure and interrupted activation restore the captured release state |
| Immutable retry | an interrupted same-SHA promotion is reusable only when every allowlisted payload byte matches |
| Callback compatibility | v2 is emitted while the previous callback shape still decodes for the existing link-cache TTL |
| Link routing and item selection | visible and hidden Telegram links reach their intended handler, YouTube video URL aliases share one request, and numbered Instagram and X links preserve item and output selection |

Additional lifecycle regressions live in
`tests/test_download_stream_lifecycle.py`, `tests/test_readiness_lifecycle.py`,
`tests/core/test_job_store_transactions.py`, and
`tests/test_ig_callback_chains.py`. They exercise these boundaries:

- HTTP responses retain ownership of materialized media until response cleanup,
  including a disconnect before the first body chunk. Fallback subprocess
  failures terminate the stream rather than produce a successful EOF; once
  headers have been sent, the failure cannot become a JSON error response.
  GIF relay cleanup is awaited while preserving the intentional 60-second
  conversion cutoff for a source that is still running.
- Durable readiness probes cancel and await their sibling async probes on
  dependency failure, timeout, or request cancellation. Local Bot API probes
  remain shared when an individual readiness caller disconnects.
- Failed SQLite transaction admission closes its connection. Album reservations
  roll back as a unit, and a failed delivery-receipt commit retains the prior
  uncertain reservation after reopening the store.
- Authorized Instagram menu selections retain item order, authorization scope,
  and the requested clip through the shared pipeline. New highlight cache
  entries retain `items` and `section`; existing list-shaped entries remain
  readable. Malformed cached item timestamps expire the selection before any
  selected media is sent. Partial success/uncertainty prevents replay within
  the same durable job.

The [November 13 state-machine audit](testing/2026-11-13-state-machines.md)
records the lifecycle inventory, reproduced transition failures, and regression
commands. Its additional offline contracts are:

- An unresolved delivery reservation is already uncertain, including before its
  final receipt is written. Concurrent sends and a replacement worker cannot
  reopen it. Known failed attempts remain eligible for retry.
- New picker, back, and slideshow controls resolve an expiring request snapshot
  bound to the originating user and chat. Opening a later request cannot change
  an earlier menu. Existing callback shapes remain readable during their TTL.
  Overlapping presses of one media request share one active operation; later
  deliberate reuse remains allowed. Preference updates and reset serialize per
  user within the supported single-process profile.
- Circuit outcomes carry the generation that admitted their attempt. A late
  success, failure, or cancellation cannot mutate a newer half-open probe.
  Cobalt origin failures retain retryable alternatives and their longest valid
  server delay rather than disabling the provider from the final origin alone.
- Lifespan shutdown, process spawning/teardown, heartbeat cleanup, and disk reads
  retain their owners through repeated cancellation. Process slots and media
  files are released after owned work settles.
- Each queued waiter owns one position notifier. Grant or withdrawal cancels and
  joins it before returning, so queue captions cannot overwrite download
  progress. Optional UI calls are bounded by the smaller of five seconds and
  the queue timeout, and execute outside the queue lock.
  A lease rejects concurrent acquisition, and legacy enqueue cannot replace a
  task's existing slot owner.
- File-cache replacement, deletion, expiry, and eviction clean up a source only
  after its last cache entry disappears. Alias insertion transfers ownership
  before eviction callbacks run. Legacy progress tasks, split parts, and
  unpublished gallery-dl directories also retain an explicit cleanup owner.

The legacy-cleanup regressions in `tests/test_callback_resource_regressions.py`,
`tests/test_gif_local_source_binding.py`, `tests/test_gif_callback_chain.py`,
`tests/test_direct_highlight_chain.py`,
`tests/media/test_legacy_cleanup_regressions.py`,
`tests/test_legacy_instagram_pinterest_streams.py`, and
`tests/core/test_posix_process_cleanup.py` additionally cover:

- GIF export and animation conversion use the actual callback message's Telegram
  source identity when available. URL-only GIF cache entries are no longer read;
  they expire naturally. Existing successful or uncertain receipts for the same
  single-media callback job still prevent replay after link-cache expiry.
  Owned downloads and generated files are cleaned on early return, failure, and
  cancellation; unrelated cached sources remain available.
- Native GIF documents are capped at 8 MiB. Small original GIFs retain their
  exact bytes. Oversize renders are removed and retried at lower dimensions,
  frame rate, or palette size, using the complete source. Uncapped cached
  document IDs are bypassed without changing durable delivery keys or legacy
  callback formats.
- Confirmed local video/animation uploads bind their exact Telegram identity to
  the unchanged local source. GIF callbacks can reuse that source when cloud
  `getFile` rejects a file over 20 MB or Local Bot API recovery is unavailable.
  A successfully generated animation transfers into the bounded file cache so
  its native GIF button uses those exact bytes. Expiry and eviction remove the
  retained output; failed, uncertain, and cancelled sends retain no such owner.
- Direct highlight producers retain clip metadata, and direct authorized album
  candidates validate source indexes before applying an ordered selection.
- Download cancellation retains file ownership until an active disk worker
  settles. Failed slideshow image siblings are cancelled and joined before
  cleanup. Legacy streams enforce actual byte caps, reject empty or truncated
  identity-encoded responses, and retain support for decoded compressed bodies.
- POSIX group cleanup kills remaining descendants after the leader exits,
  including normal completion. Cross-platform boundary tests run on Windows;
  real POSIX socket/descendant tests require a POSIX host.

Transient recovery regressions in `tests/media/test_race.py`,
`tests/media/test_proxy_routes.py`, `tests/media/providers/test_http_providers.py`
and `tests/media/test_transport.py` exercise same-request recovery after
connection/probe failure, bounded retries and `Retry-After`, fresh-route
priority, cancellation during backoff, local-extractor time sharing, and
gallery-dl empty-result fallback without poisoning shared route health.
The HTTP provider suite also checks FxTwitter variant dimensions and ranking
when format entries omit width, height, or bitrate. The sanitized
`fxtwitter-variant-dimensions.json` fixture preserves the response shape observed
for the reported post on November 13, 2026: a 2160 x 3840 original with a
720 x 1280 MP4 variant. Identifiers and CDN filenames are synthetic, and query
strings are removed. These offline checks preserve exact quality rejection and
do not establish production-IP reachability or Telegram delivery.
The proxy-route suite also verifies YouTube direct fallback after both configured
SOCKS routes refuse connections, direct source affinity, and a full extraction
budget for the fallback within the overall race timeout.
`tests/media/test_youtube_route_race.py` verifies that parallel public YouTube
downloads choose the first validated complete file, cancel and join the losing
route, retain one delivery, bypass both lanes on a file-ID cache hit, and share
one pair of attempts across concurrent callers. It also covers cancellation
during validation and loser cleanup, simultaneous completions, scoped network
affinity and shared cooldown, and one winning materialization measurement.
Production probe errors are tested through the real transport boundary with
controlled responses, including DNS failure versus an unsafe DNS answer.
`tests/media/test_curl_routes.py` additionally uses local HTTP and SOCKS peers
with isolated subprocess environments to verify that actual libcurl ignores
ambient proxy variables for direct routes and honors a configured proxy even
under `NO_PROXY=*`.
These offline checks do not establish current provider reachability or identify
which production SOCKS endpoint caused a previously reported refusal.

`tests/test_runtime_configuration.py` verifies that invalid drain deadlines fail
before acquiring lifespan resources and that shutdown uses the captured valid
deadline. `tests/deploy/test_ci_environment.py` and
`tests/deploy/test_release_environment.py` execute isolated workflow/release
boundaries with test fixtures and stub Docker; these are not real Compose checks.
Both test and deploy workflows parse all five release scripts individually.
The CI regression injects an error into each script in turn and verifies that
valid scripts are parsed without executing them before Compose validation.
Windows subprocess fixtures observe readiness before measuring behavior, retaining
the two-second cancellation and five-second singleflight reentry limits.
Type checks target both Linux and Windows in pre-commit and CI. The native Job
Object helpers reject unsupported platforms before loading a Windows DLL or
acquiring native resources; their host-independent regressions run on both OSes.

The previous callback shape must remain accepted for at least
`LINK_TTL_MINUTES` (currently 60 minutes by default) after the release that starts
emitting v2 callbacks. Extending that decoder is harmless; removing it before the
TTL expires breaks already displayed Telegram buttons.

The full local verification checkpoint for this task is:

```sh
python -m pytest tests -q
ruff check app tests
mypy app --no-incremental --platform linux
mypy app --no-incremental --platform win32
for script in scripts/bootstrap-production.sh scripts/bootstrap-migrate-production.sh \
  scripts/deploy-release.sh scripts/preflight-production.sh scripts/rollback-release.sh; do
  bash -n "$script" || exit
done
```

Run `docker compose config --quiet` when Docker is installed so resolved proxy
credentials and other secrets are not printed. Lack of Docker is reported,
not emulated and not described as a successful Compose runtime check.

Use an isolated test environment rather than the production `.env`. The webhook
fixtures expect `TELEGRAM_SECRET_TOKEN=test-secret`; preserve that value instead
of overriding it with another CI placeholder. `tests/conftest.py` supplies the
test defaults when those variables are absent.

When exporting a Windows checkout for Linux verification, preserve the LF
line endings in committed shell scripts:

```sh
git -c core.autocrlf=false archive --format=tar --output=source.tar <tested-sha>
```

An archive converted to CRLF by local Git settings does not reproduce the Linux
release checkout and can fail before a deployment script reaches its checks.

### YouTube audio and HTTP transport checks

The focused provider, request identity, and transport suites verify original
audio selection, explicit language overrides, exclusion of dubs from candidate
fallbacks, muxed-format eligibility, and known-language preservation on refresh.
They also cover bounded range responses and cancellation of unread HTTP
transfers. Run them explicitly with:

```sh
python -m pytest tests/media/providers/test_ytdlp_provider.py \
  tests/media/test_models.py tests/media/test_transport.py \
  tests/media/test_range_downloads.py tests/media/test_proxy_routes.py --no-cov -q
```

An original-audio live check should compare the decoded output audio with the
independently downloaded original track. A format label or the presence of any
audio stream alone does not establish that an automatic dub was avoided.

## The 24-link YouTube manifest

[`tests/fixtures/youtube-acceptance.json`](../tests/fixtures/youtube-acceptance.json)
contains exactly 12 Shorts and 12 ordinary-video candidates. Their public
metadata and recorded traits were checked without downloading the media, but
that metadata check is not production-IP evidence. The independently reviewed
set is checked in with `approval.status = "approved"` so the controlled Task 14
runner can use it; approval selects test material and does not claim delivery.

Before every Task 14 run, the operator must still verify that all 24 candidate
URLs remain public, that their traits remain suitable, and that the media is
safe to exercise. CI never changes approval fields automatically. The schema is
[`youtube-acceptance.schema.json`](../tests/fixtures/youtube-acceptance.schema.json).
The acceptance validator also requires unique URLs and aggregate coverage of:

- vertical and horizontal media;
- short and long duration;
- 720p and 1080p;
- separate audio/video streams;
- multiple audio tracks;
- a recent public upload;
- an expected delivered file larger than 50 MB.

Approval selects test material; it is not evidence that any route delivered it.

## Current verification boundary

The local yt-dlp/Deno/EJS/PO-token route and the provider adapters are implemented
and covered by offline contracts. Cobalt and SnapSave require explicit
contract-verification configuration before their routes are eligible. TikWM,
SSSTik, FxTwitter, Pinterest, gallery-dl, and yt-dlp availability still depends on
the public source and the network location.

As of this documentation task, there is **no checked-in production-IP evidence**
that a free independent external YouTube route performs complete delivery without
cookies, proxies, payment, or manual CAPTCHA. This remains an open Task 14
criterion. Metadata, a provider health endpoint, a web page, or a GitHub-hosted
diagnostic does not close it.

The [October 4 verification record](verification-2026-10-04.md) documents the
reported Short downloaded through the primary and backup SOCKS5 routes and the
separate original-audio comparison. These checks exercise the local yt-dlp
backend through approved proxies. They do not establish an independent YouTube
provider, a 24-link result, p50/p95 latency, or Telegram full-delivery acceptance.

## Opt-in network diagnostics

`.github/workflows/integration.yml` always runs offline acceptance. Its existing
real yt-dlp/ffmpeg network diagnostics run only through an explicit
`workflow_dispatch` input, `run_live_diagnostics=true`. They execute from a
GitHub-hosted runner and are labelled diagnostic; they are not production-IP
acceptance and are not a required gate on every push.

The production live run is separately authorized. Do not make it automatic, add
personal cookies, switch to a paid service, or route it through an unapproved
proxy merely to produce a green report.

## Controlled Task 14 run

The currently authorized production check is a bounded representative smoke,
not the multi-hour statistical experiment originally proposed for Task 14. For
either runtime profile it runs only the first approved Short once with a cold
state. It does not run a warm repeat, the other 23 links, or three time windows.
The resulting report must mark latency p50/p95, the 25% improvement target, and
statistical success rate as `NOT_MEASURED` and `accepted=false`; the single
delivery result must never be extrapolated into a release-performance claim.

Run the collector only from the trusted production host in a private directory.
For `legacy-baseline`, `scripts/media-acceptance-docker-adapter.py` starts a
one-shot container from the exact attested image. It does not post to the running
bot, start the application lifespan, install a webhook, or share the production
Redis/cache state. The one-shot imports the legacy orchestrator and processes one
case synchronously; process exit is its terminal boundary. `BOT_TOKEN` and
`ADMIN_CHAT_ID` enter that container only through process substitution from the
running bot's environment. They never enter host stdout, an evidence file, or a
command argument. Do not put a secret, candidate URL, or signed media URL in an
environment variable or command argument.

For `candidate`, the collector first proves an exact digest/release binding,
quiescent metrics, and exact case-scoped cache eviction. It then posts one
synthetic update to the configured administrative delivery target and observes
the durable job, correlated events, metrics, and delivery outcome. The
authenticated webhook records the synthetic update and its evidence correlation
in one transaction. An ordinary Telegram update or a duplicate update ID cannot
acquire that association. The atomic
`IN_FLIGHT` reservation and audited-reconciliation rule are identical to the
full collector, so an unknown submit outcome is never replayed automatically.

First run the no-send preflight. Use `legacy-baseline` for the existing legacy
image (`/health`, legacy timing counters, `inf:<exact URL>` cache) and `candidate`
for the new image (`/health/ready`, durable JobStore, Local Bot API, exact 2,000
MB media policy, and MediaCache keys). Both profiles require the actual 2 GiB bot
cgroup limit and a running `bot` belonging to the named Compose project. This
candidate example does not submit an update:

```sh
RELEASE_SHA=0123456789abcdef0123456789abcdef01234567
EXPECTED_IMAGE_ID=sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
export APP_RELEASE="$RELEASE_SHA"
export BOT_IMAGE=ghcr.io/<owner>/<repository>@sha256:<64-hex-registry-digest>
printf '{}\n' | python3 scripts/media-acceptance-docker-adapter.py \
  --project-dir /opt/ytdlbot \
  --project-name ytdlbot \
  --compose-file docker-compose.yml \
  --expected-release "$RELEASE_SHA" \
  --expected-image-id "$EXPECTED_IMAGE_ID" \
  --runtime-profile candidate \
  preflight
```

`EXPECTED_IMAGE_ID` must come from the reviewed build/deployment record, not be
discovered and trusted by the same collection command. Candidate preflight also
requires `APP_RELEASE` to equal `RELEASE_SHA` and the configured image reference
to be pinned by registry digest. Export the non-secret `APP_RELEASE` and
`BOT_IMAGE` values so Compose can resolve the immutable candidate file before it
selects the already-running bot container; do not copy values out of the secret
project environment.

After that no-send preflight, collect and finalize the one candidate smoke:

```sh
install -d -m 0700 /var/lib/ytdlbot/media-evidence
ADAPTER="python3 scripts/media-acceptance-docker-adapter.py --project-dir /opt/ytdlbot --project-name ytdlbot --compose-file docker-compose.yml --expected-release ${RELEASE_SHA} --expected-image-id ${EXPECTED_IMAGE_ID} --runtime-profile candidate"
python3 scripts/collect-media-release-evidence.py collect-window \
  --manifest tests/fixtures/youtube-acceptance.json \
  --output "/var/lib/ytdlbot/media-evidence/${RELEASE_SHA}-smoke.json" \
  --window window-1 \
  --release-sha "$RELEASE_SHA" \
  --correlation-prefix "media-smoke-${RELEASE_SHA}" \
  --timeout-seconds 300 \
  --collected-at 2026-09-20T22:20:00Z \
  --adapter-command "$ADAPTER" \
  --plan smoke

python3 scripts/collect-media-release-evidence.py finalize-smoke \
  --window-file "/var/lib/ytdlbot/media-evidence/${RELEASE_SHA}-smoke.json" \
  --output "/var/lib/ytdlbot/media-evidence/${RELEASE_SHA}-smoke-report.json" \
  --collected-at 2026-09-20T22:25:00Z
```

The current VPS legacy baseline has this reviewed deployment/image pair. Create
its explicit attestation in the private evidence directory:

```sh
install -d -m 0700 /var/lib/ytdlbot/media-evidence
cat > /var/lib/ytdlbot/media-evidence/legacy-attestation.json <<'JSON'
{"deployment_sha":"5c1aaa1b786a92e979f80b09033b71978cbae701","image_id":"sha256:2b109643e8cb04386b2508d112cbab02b1648e2b02f1827356039a59448ef3cf"}
JSON
chmod 0400 /var/lib/ytdlbot/media-evidence/legacy-attestation.json
```

Run the baseline preflight with that exact pair, never an unattested caller SHA:

```sh
BASELINE_SHA=5c1aaa1b786a92e979f80b09033b71978cbae701
BASELINE_IMAGE_ID=sha256:2b109643e8cb04386b2508d112cbab02b1648e2b02f1827356039a59448ef3cf
printf '{}\n' | python3 scripts/media-acceptance-docker-adapter.py \
  --project-dir /opt/ytdlbot \
  --project-name ytdlbot \
  --compose-file docker-compose.yml \
  --expected-release "$BASELINE_SHA" \
  --expected-image-id "$BASELINE_IMAGE_ID" \
  --legacy-attestation /var/lib/ytdlbot/media-evidence/legacy-attestation.json \
  --runtime-profile legacy-baseline \
  preflight
```

The no-send legacy preflight starts the same isolated image with Redis, webhook,
cookies, provider credentials, platform proxy settings, and every standard
upper/lowercase HTTP proxy environment variable cleared. It verifies the
orchestrator import, Local Bot API configuration, administrative delivery target,
legacy 900 MB policy, and 2 GiB cgroup limit, then exits without processing or
sending media. A project-scoped `flock` and deterministic labelled container name
prevent overlapping one-shot runners. The container is read-only and has private
tmpfs-backed temp and cache directories. On timeout or interruption the adapter
force-removes only the exact labelled evidence container and polls until Docker
proves it absent while the project lock is still held. Failure to prove absence
is a hard failure; the unresolved `IN_FLIGHT` reservation still blocks replay.

After preflight, collect exactly one smoke record. `window-1` is retained only as
the schema-compatible bounded run identifier; it is not one of three statistical
windows:

```sh
install -d -m 0700 /var/lib/ytdlbot/media-evidence
BASELINE_SHA=5c1aaa1b786a92e979f80b09033b71978cbae701
BASELINE_IMAGE_ID=sha256:2b109643e8cb04386b2508d112cbab02b1648e2b02f1827356039a59448ef3cf
ADAPTER="python3 scripts/media-acceptance-docker-adapter.py --project-dir /opt/ytdlbot --project-name ytdlbot --compose-file docker-compose.yml --expected-release ${BASELINE_SHA} --expected-image-id ${BASELINE_IMAGE_ID} --legacy-attestation /var/lib/ytdlbot/media-evidence/legacy-attestation.json --runtime-profile legacy-baseline"
python3 scripts/collect-media-release-evidence.py collect-window \
  --manifest tests/fixtures/youtube-acceptance.json \
  --output "/var/lib/ytdlbot/media-evidence/${BASELINE_SHA}-smoke.json" \
  --window window-1 \
  --release-sha "$BASELINE_SHA" \
  --correlation-prefix "media-smoke-${BASELINE_SHA}" \
  --timeout-seconds 300 \
  --collected-at 2026-09-20T12:00:00Z \
  --adapter-command "$ADAPTER" \
  --plan smoke

python3 scripts/collect-media-release-evidence.py finalize-smoke \
  --window-file "/var/lib/ytdlbot/media-evidence/${BASELINE_SHA}-smoke.json" \
  --output "/var/lib/ytdlbot/media-evidence/${BASELINE_SHA}-smoke-report.json" \
  --collected-at 2026-09-20T12:10:00Z
```

Legacy independent-provider telemetry is explicitly unavailable. Neither legacy
nor candidate smoke can satisfy comparative or statistical release acceptance;
the candidate smoke proves only its one representative delivery outcome.

Before the one-shot container starts, the output is atomically replaced with an
`IN_FLIGHT` reservation containing deterministic update/correlation IDs. After
an SSH loss, timeout, or unknown result, resume hard-stops and never launches the
case again. `Future.cancel()` is not application cancellation. A timeout asks the
legacy adapter to stop only the deterministic, correctly labelled evidence
container. A candidate image with scoped cancellation support uses the
container-local JobStore to request cancellation by the persisted evidence
correlation. The adapter waits up to five seconds for the store to acknowledge
withdrawal before claim or for the live worker to join the targeted handler and
release its resources. The running worker stops accepting new delivery attempts
for that job once the request is recorded. Delivery receipts retain their
actual outcomes, including successful items and uncertain in-flight sends.

An unknown correlation, a naturally completed job, or cleanup past the deadline
leaves cancellation unconfirmed. An older rollback image can read the same
database and cannot replay a confirmed cancellation. It does not recognize a
pending request. If the candidate cannot confirm cleanup before rollback,
reconcile the job and its receipts before deciding what happened. Confirmed
cancellation also requires reconciliation because Telegram may have received
part of the request before cancellation. The `IN_FLIGHT` reservation remains
unresolved for both profiles until an operator records an audited decision:

```sh
python3 scripts/collect-media-release-evidence.py reconcile-in-flight \
  --output "/var/lib/ytdlbot/media-evidence/${BASELINE_SHA}-smoke.json" \
  --decision confirmed-not-accepted \
  --audited-by release-owner \
  --reconciled-at 2026-09-20T12:15:00Z
```

The adapter protocol is JSON on standard input/output. In smoke mode the
collector invokes `identity`, `observe-isolated`, and, only after a timeout,
`cancel`. Nonzero exit, invalid JSON, or output outside the closed enums fails
without echoing adapter stdout/stderr. The case URL travels only over stdin. The
isolated harness measures its own cgroup CPU and sums `VmRSS` for its process
tree, wraps the real legacy Telegram sender to confirm terminal delivery, and
reports only a closed sanitized observation. It never starts `app.main`, never
calls webhook APIs, never uses production Redis, never runs `FLUSHDB` or a cache
scan, and never deletes a shared media directory.

There is intentionally no fallback that guesses first-byte latency, derives CPU
from wall time, labels temporary-directory growth as downloaded bytes, or calls
a downloaded file a successful Telegram delivery. Legacy first-byte remains
`unavailable`; downloaded bytes may use only the exact file size observed at the
wrapped delivery boundary. Missing attribution stays `null` with closed
`unavailable` metadata.

A run counts as success only when the requested media is fully delivered through
Telegram with the requested kind, quality/clip/audio policy, album completeness,
and orientation. Resolver metadata or a downloaded file without confirmed
delivery is not success.

The smoke record collects:

- `resolve`, `first_byte`, `materialize`, and `deliver` latency in seconds;
- confirmed `full_delivery` and the failure stage when false;
- categorized HTTP 403 and 429 causes (never raw signed URLs or response secrets);
- downloaded and wasted bytes; candidate runs derive downloaded bytes from the
  single correlated `media-measurement` event for the winning materialization;
- measured process CPU seconds and peak resident memory as `peak_rss_bytes`;
  keep wall-clock transform workload separate when process CPU is unavailable;
- whether independent-route attempt telemetry is available, its exact-metric or
  correlated-event provenance, and—only then—whether the route was attempted and
  succeeded. Provider configuration alone is not an attempt. If neither signal
  exists (legitimate for the legacy image), all route outcomes are explicitly
  unavailable and the comparison fails closed.

Every available latency value must be finite and non-negative. A successful
delivery may record first-byte as `null` only with explicit `unavailable`
metadata; that is truthful evidence, but `measurement_complete=false` makes the
release comparison fail. Failed runs may use `null` for stages they did not
reach.

The smoke report performs no cohort aggregation. It preserves the exact runtime
image identity/reference and binding method plus
`current_memory_limit_bytes`. Only `representative_delivery_smoke` is measured;
p50/p95, 25% improvement, and statistical success-rate decisions are explicitly
not measured and not accepted.

## Redacted evidence format

The full multi-window contract remains documented by
[`media-release-evidence.schema.json`](../tests/fixtures/media-release-evidence.schema.json),
but it is not produced or accepted by the authorized smoke plan. A future full
run would require separate approval because it is intentionally long-running.
The pinned Draft 2020-12 validator and semantic checks continue to fail closed
for any such supplied full report.

The smoke report instead contains one redacted legacy or candidate run and four
explicit decisions:

- `representative_delivery_smoke` is `MEASURED` and reflects only that run;
- `latency_p50_p95` is `NOT_MEASURED` and not accepted;
- `candidate_improvement_25_percent` is `NOT_MEASURED` and not accepted;
- `statistical_success_rate` is `NOT_MEASURED` and not accepted.

Both formats preserve:

- exact release SHA and SHA-256 of the approved manifest;
- exact runtime image ID/reference and legacy-attestation or candidate-digest binding;
- an explicit production-IP attestation;
- the four stage latencies, full delivery, 403/429 causes, bytes, CPU, peak RSS,
  and independent-route outcome;
- the positive `current_memory_limit_bytes` used by the deployment;
- affirmative redaction flags for URL hashing and removal of tokens, signed query
  strings, and cookies.

HTTP failure causes and independent-route classes are closed enums, so a raw URL,
token, or arbitrary provider response cannot be smuggled into a nominally
redacted field. `full_delivery` and `failure_stage` must agree. The smoke command
accepts exactly one `short`/`cold` record and refuses to finalize an unresolved
`IN_FLIGHT` reservation.

The integration-marked evidence validator remains excluded by default. It runs
only when explicitly selected and given `YOUTUBE_ACCEPTANCE_MANIFEST` plus
`MEDIA_RELEASE_EVIDENCE` paths:

```sh
YOUTUBE_ACCEPTANCE_MANIFEST=/secure/run/youtube-acceptance.json \
MEDIA_RELEASE_EVIDENCE=/secure/run/candidate.json \
python -m pytest tests/acceptance/test_media_release.py \
  -m integration --no-cov -q
```

Only redacted evidence is eligible to enter
`artifacts/media-release/<sha>/`. Raw logs, Telegram tokens, cookies, provider
keys, signed CDN query strings, chat/user identifiers, and unredacted URLs do not
belong in Git.

## Failure scenarios covered offline

The focused offline contracts cover behavior for:

- local extractor failure while an eligible independent route is available;
- independent route failure while local extraction remains available;
- expired signed CDN URL and bounded re-resolution;
- missing audio, wrong orientation, and cancelled mux/conversion;
- durable inbox recovery across SIGTERM/SIGKILL;
- completed delivery skip and uncertain delivery non-replay;
- drain deadline and webhook preservation;
- successful activation, readiness rollback, stale SHA, concurrent deploy,
  interrupted SSH, and insufficient disk;
- bootstrap media/state mount migration while preserving Telegram session and
  Redis volumes and leaving neighboring projects untouched.

## Release decision

The comparison targets from the binding plan remain decision criteria, not
current claims: on platforms with two working providers, cold p95 should improve
by at least 25% versus the production baseline; full-delivery success must not
regress; CPU/RAM must remain within current limits; and racing must not create
duplicate sends. The one-case smoke cannot decide the first two criteria, so its
report records them as `NOT_MEASURED`/not accepted and must not be used to approve
a release on statistical grounds.

Neither acceptance nor rollback rewinds SQLite or Redis data. Database migrations
must remain backward-compatible with the previous bot image.
