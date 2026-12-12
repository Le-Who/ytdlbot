from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from app.core.media_cache import (
    CachedDelivery,
    CachedSignedURL,
    MediaCache,
    MemoryLeaseManager,
    RedisLeaseManager,
    StableMediaMetadata,
)
from app.services.media.models import (
    ClipInterval,
    MediaKind,
    MediaRequest,
    QualityPolicy,
)

DAY = 24 * 60 * 60


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeRedis:
    """Small Redis boundary fake with expiry and atomic script semantics."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.values: dict[str, tuple[bytes, float | None]] = {}
        self.eval_calls = 0

    def _live(self, key: str) -> tuple[bytes, float | None] | None:
        value = self.values.get(key)
        if value is not None and value[1] is not None and value[1] <= self.clock():
            self.values.pop(key, None)
            return None
        return value

    async def get(self, key: str) -> bytes | None:
        return await self.getex(key)

    async def getex(self, key: str, *, ex: int | None = None) -> bytes | None:
        value = self._live(key)
        if value is None:
            return None
        if ex is not None:
            self.values[key] = (value[0], self.clock() + ex)
        return value[0]

    async def set(
        self,
        key: str,
        value: bytes | str,
        *,
        ex: int | None = None,
        px: int | None = None,
        nx: bool = False,
    ) -> bool | None:
        if nx and self._live(key) is not None:
            return None
        encoded = value.encode() if isinstance(value, str) else value
        ttl = ex if ex is not None else (px / 1000 if px is not None else None)
        self.values[key] = (
            encoded,
            None if ttl is None else self.clock() + ttl,
        )
        return True

    async def delete(self, key: str) -> int:
        if ":lease:" in key:
            raise AssertionError("lease deletion must use compare-and-delete Lua")
        return int(self.values.pop(key, None) is not None)

    async def eval(
        self, script: str, key_count: int, key: str, owner: str | bytes, *args: str
    ) -> int:
        del key_count
        self.eval_calls += 1
        value = self._live(key)
        expected = owner.encode() if isinstance(owner, str) else owner
        if value is None or value[0] != expected:
            return 0
        if "del" in script:
            self.values.pop(key, None)
            return 1
        ttl_ms = int(args[0])
        self.values[key] = (value[0], self.clock() + ttl_ms / 1000)
        return 1


class ReplacingRedis(FakeRedis):
    replacement: bytes | None = None

    async def getex(self, key: str, *, ex: int | None = None) -> bytes | None:
        payload = await super().getex(key, ex=ex)
        if self.replacement is not None:
            await self.set(key, self.replacement, ex=10)
            self.replacement = None
        return payload


def request(**changes: Any) -> MediaRequest:
    base = MediaRequest.from_url(
        "https://youtu.be/abc123",
        kind=MediaKind.VIDEO,
        quality=QualityPolicy(max_edge=1080),
        audio_format="mp3",
        audio_language="uk",
        clip=ClipInterval(10, 20),
        album_selection=(3, 1),
        watermark_allowed=False,
        caller_scope="chat:1",
        auth_scope="public",
        exact=True,
    )
    return replace(base, **changes)


def delivery(file_id: str = "cached-file-id") -> CachedDelivery:
    return CachedDelivery(
        file_id=file_id,
        telegram_type=MediaKind.VIDEO,
        item_index=0,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("use_redis", [False, True])
async def test_public_file_id_reuse_is_bot_scoped_and_sliding_for_thirty_days(
    use_redis,
):
    """Catches per-chat fragmentation, cross-bot reuse, and fixed (non-sliding) TTL."""
    clock = Clock()
    cache = MediaCache(FakeRedis(clock) if use_redis else None, clock=clock)
    first = request(caller_scope="chat:1")
    equivalent = request(caller_scope="chat:999")

    await cache.put_delivery(first, bot_id="bot-a", delivery=delivery())
    clock.advance(29 * DAY)
    assert await cache.get_delivery(equivalent, bot_id="bot-a") == delivery()

    clock.advance(2 * DAY)
    assert await cache.get_delivery(equivalent, bot_id="bot-a") == delivery()
    assert await cache.get_delivery(equivalent, bot_id="bot-b") is None

    clock.advance(30 * DAY + 1)
    assert await cache.get_delivery(equivalent, bot_id="bot-a") is None


@pytest.mark.parametrize("corrupt", [False, True])
async def test_cache_read_cannot_refresh_or_remove_a_concurrent_replacement(corrupt):
    clock = Clock()
    redis = ReplacingRedis(clock)
    cache = MediaCache(redis, clock=clock)
    key = cache.record_key("file-id", request(), bot_id="bot-a")
    await cache.put_delivery(request(), bot_id="bot-a", delivery=delivery("fresh"))
    fresh = await redis.get(key)
    if corrupt:
        await redis.set(key, b"not-json")
    else:
        await cache.put_delivery(request(), bot_id="bot-a", delivery=delivery("old"))

    redis.replacement = fresh
    assert await cache.get_delivery(request(), bot_id="bot-a") == (
        None if corrupt else delivery("old")
    )
    assert await redis.get(key) == fresh
    clock.advance(10)
    assert await redis.get(key) is None


async def test_expired_signed_url_read_preserves_replacement():
    clock = Clock()
    redis = ReplacingRedis(clock)
    cache = MediaCache(redis, clock=clock)
    key = cache.record_key("signed-url", request())
    fresh = CachedSignedURL("https://example.com/fresh", "cdn", clock() + 10)
    await cache.put_signed_url(request(), fresh)
    replacement = await redis.get(key)
    old = CachedSignedURL("https://example.com/old", "cdn", clock() + 0.5)
    await cache.put_signed_url(request(), old)
    clock.advance(0.5)

    redis.replacement = replacement
    assert await cache.get_signed_url(request()) is None
    assert await cache.get_signed_url(request()) == fresh


@pytest.mark.asyncio
async def test_file_id_key_isolates_every_output_equivalence_field_and_version():
    """Catches reuse across a changed transform, request policy, or auth boundary."""
    clock = Clock()
    redis = FakeRedis(clock)
    cache = MediaCache(redis=redis, clock=clock, transform_version="pipeline-v7")
    base = request()
    await cache.put_delivery(base, bot_id="bot-a", delivery=delivery())

    variants = [
        request(kind=MediaKind.AUTO),
        request(quality=QualityPolicy(max_edge=720)),
        request(audio_format="m4a"),
        request(audio_language="en"),
        request(clip=ClipInterval(11, 20)),
        request(album_selection=(1, 3)),
        request(watermark_allowed=True),
        request(exact=False),
        request(auth_scope="instagram:user-2", caller_scope="chat:2"),
    ]

    for changed in variants:
        assert await cache.get_delivery(changed, bot_id="bot-a") is None

    upgraded = MediaCache(
        redis=redis,
        clock=clock,
        transform_version="pipeline-v8",
    )
    assert await upgraded.get_delivery(base, bot_id="bot-a") is None


@pytest.mark.asyncio
async def test_invalid_file_id_is_evicted_without_touching_other_record_types():
    """Catches retry loops that keep a rejected Telegram identifier cached."""
    cache = MediaCache()
    media_request = request()
    metadata = StableMediaMetadata(
        platform="youtube",
        media_id="abc123",
        kind=MediaKind.VIDEO,
        title="Example",
        duration_seconds=42.0,
        width=1080,
        height=1920,
        item_count=1,
        album_order=(),
        provider="ytdlp",
    )
    await cache.put_metadata(media_request, metadata)
    await cache.put_delivery(media_request, bot_id="bot-a", delivery=delivery())

    await cache.evict_delivery(media_request, bot_id="bot-a", item_index=0)

    assert await cache.get_delivery(media_request, bot_id="bot-a") is None
    assert await cache.get_metadata(media_request) == metadata


@pytest.mark.parametrize(
    "invalid",
    [
        {"item_index": 1},
        {"item_index": 0.5},
        {"file_id": None},
        {"telegram_type": "unknown"},
    ],
)
async def test_invalid_cached_delivery_cannot_supply_another_album_item(invalid):
    clock = Clock()
    redis = FakeRedis(clock)
    cache = MediaCache(redis=redis, clock=clock)
    key = cache.record_key("file-id", request(), bot_id="bot-a")
    payload = {"item_index": 0, "file_id": "other", "telegram_type": "video"}
    await redis.set(key, json.dumps(payload | invalid))

    assert await cache.get_delivery(request(), bot_id="bot-a") is None
    assert await redis.get(key) is None


async def test_records_must_match_their_metadata_and_variant_keys():
    clock = Clock()
    redis = FakeRedis(clock)
    cache = MediaCache(redis=redis, clock=clock)
    key = cache.record_key("metadata", request())
    await redis.set(
        key,
        json.dumps(
            {
                "platform": "youtube",
                "media_id": "other",
                "kind": "video",
                "album_order": [],
                "item_count": 1,
            }
        ),
    )
    assert await cache.get_metadata(request()) is None
    assert await redis.get(key) is None

    signed = CachedSignedURL(
        "https://example.com/video", "provider", clock() + 10, variant_id="720"
    )
    await cache.put_signed_url(request(), signed)
    key = cache.record_key("signed-url", request(), variant_id="1080")
    await redis.set(
        key,
        await redis.get(cache.record_key("signed-url", request(), variant_id="720")),
    )
    assert await cache.get_signed_url(request(), variant_id="1080") is None
    assert await redis.get(key) is None
    assert await cache.get_signed_url(request(), variant_id="720") == signed


async def test_memory_capacity_uses_earliest_expiry_after_refresh_and_ties():
    clock = Clock()
    cache = MediaCache(clock=clock, max_memory_entries=2, delivery_ttl=10)
    for bot in ("a", "b"):
        await cache.put_delivery(request(), bot_id=bot, delivery=delivery(bot))
    clock.advance(5)
    assert await cache.get_delivery(request(), bot_id="a") == delivery("a")
    await cache.put_delivery(request(), bot_id="c", delivery=delivery("c"))
    assert await cache.get_delivery(request(), bot_id="b") is None
    clock.advance(5)
    await cache.put_delivery(request(), bot_id="d", delivery=delivery("d"))
    assert await cache.get_delivery(request(), bot_id="a") is None
    assert await cache.get_delivery(request(), bot_id="c") == delivery("c")
    clock.advance(10)
    assert await cache.get_delivery(request(), bot_id="d") is None
    assert await cache.get_delivery(request(), bot_id="c") is None


@pytest.mark.asyncio
async def test_stable_metadata_and_signed_urls_use_separate_records_and_ttls():
    """Catches signed URLs or temporary info paths leaking into durable metadata."""
    clock = Clock()
    redis = FakeRedis(clock)
    cache = MediaCache(
        redis=redis,
        clock=clock,
        metadata_ttl=DAY,
        signed_url_ttl=60,
    )
    media_request = request()
    metadata = StableMediaMetadata(
        platform="youtube",
        media_id="abc123",
        kind=MediaKind.VIDEO,
        title="Example",
        duration_seconds=42.0,
        width=1080,
        height=1920,
        item_count=1,
        album_order=(),
        provider="ytdlp",
    )
    signed = CachedSignedURL(
        url="https://cdn.example/video.mp4?signature=secret",
        provider="ytdlp",
        expires_at=clock() + 30,
    )

    await cache.put_metadata(media_request, metadata)
    await cache.put_signed_url(media_request, signed)

    metadata_key = cache.record_key("metadata", media_request)
    persisted = json.loads((await redis.get(metadata_key) or b"{}").decode())
    assert "signature=secret" not in json.dumps(persisted)
    assert "info_json" not in json.dumps(persisted)
    assert await cache.get_signed_url(media_request) == signed

    clock.advance(31)
    assert await cache.get_signed_url(media_request) is None
    assert await cache.get_metadata(media_request) == metadata


@pytest.mark.asyncio
async def test_redis_lease_release_and_renew_require_the_owner_token():
    """Catches stale workers deleting or extending a newer worker's lease."""
    clock = Clock()
    redis = FakeRedis(clock)
    leases = RedisLeaseManager(redis, prefix="media", clock=clock)

    owner = await leases.acquire("resolve:key", ttl=10)
    assert owner is not None
    assert await leases.acquire("resolve:key", ttl=10) is None
    assert await leases.release("resolve:key", "wrong-owner") is False
    assert await leases.renew("resolve:key", "wrong-owner", ttl=20) is False
    assert await leases.renew("resolve:key", owner, ttl=20) is True

    clock.advance(11)
    assert await leases.acquire("resolve:key", ttl=10) is None
    assert await leases.release("resolve:key", owner) is True
    assert await leases.acquire("resolve:key", ttl=10) not in {None, owner}
    assert redis.eval_calls == 4


@pytest.mark.asyncio
async def test_memory_lease_fallback_matches_owner_and_expiry_semantics():
    """Catches local fallback releasing another owner or ignoring lease expiry."""
    clock = Clock()
    cache = MediaCache(clock=clock)

    first = await cache.acquire_lease("materialize:key", ttl=5)
    assert first is not None
    assert await cache.release_lease("materialize:key", "wrong") is False
    assert await cache.acquire_lease("materialize:key", ttl=5) is None

    clock.advance(6)
    second = await cache.acquire_lease("materialize:key", ttl=5)
    assert second not in {None, first}
    assert await cache.release_lease("materialize:key", first) is False
    assert await cache.release_lease("materialize:key", second) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["acquire", "renew", "release"])
async def test_memory_lease_operations_prune_expired_unique_keys(operation: str):
    """Catches expired owner leases accumulating forever under unique keys."""
    clock = Clock()
    leases = MemoryLeaseManager(clock=clock)
    for index in range(100):
        assert await leases.acquire(f"expired-{index}", ttl=1) is not None
    clock.advance(2)

    if operation == "acquire":
        assert await leases.acquire("fresh", ttl=10) is not None
        expected_entries = 1
    elif operation == "renew":
        assert await leases.renew("missing", "wrong-owner", ttl=10) is False
        expected_entries = 0
    else:
        assert await leases.release("missing", "wrong-owner") is False
        expected_entries = 0

    assert leases.entry_count == expected_entries


@pytest.mark.parametrize(
    "header_name",
    [
        "Cookie",
        "cOoKiE",
        "Set-Cookie",
        "Authorization",
        "Proxy-Authorization",
        "Api-Key",
        "X-API-Key",
        "X-Auth-Token",
        "X-Provider-Secret",
    ],
)
def test_signed_url_cache_rejects_secret_and_unknown_headers_without_leaking_value(
    header_name: str,
):
    """Catches blacklist gaps that persist arbitrary provider credentials."""
    secret = "must-not-appear"

    with pytest.raises(ValueError) as caught:
        CachedSignedURL(
            url="https://cdn.example/video.mp4?signature=redacted",
            provider="provider",
            expires_at=2_000_000,
            headers=((header_name, secret),),
        )

    assert secret not in str(caught.value)


def test_signed_url_cache_canonicalizes_only_transport_safe_headers():
    """Catches case/whitespace variants bypassing the strict header policy."""
    record = CachedSignedURL(
        url="https://cdn.example/video.mp4?signature=redacted",
        provider="provider",
        expires_at=2_000_000,
        headers=(
            (" User-Agent ", " agent/1.0 "),
            ("RANGE", " bytes=0-1023 "),
            ("Referer", " https://origin.example/watch "),
        ),
    )

    assert record.headers == (
        ("user-agent", "agent/1.0"),
        ("range", "bytes=0-1023"),
        ("referer", "https://origin.example/watch"),
    )
    assert "agent/1.0" not in repr(record)
