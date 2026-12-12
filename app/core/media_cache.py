"""Versioned media cache records and owner-token distributed leases."""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import secrets
import time
from dataclasses import dataclass, field, replace
from itertools import count
from typing import Any, Literal, NamedTuple, Protocol
from urllib.parse import urlsplit

import msgspec

from app.services.media.models import MediaKind, MediaRequest, request_cache_key

STABLE_METADATA_TTL_SECONDS = 24 * 60 * 60
SIGNED_URL_TTL_SECONDS = 5 * 60
TELEGRAM_FILE_ID_TTL_SECONDS = 30 * 24 * 60 * 60
CACHE_SCHEMA_VERSION = "v1"
_KEY_JSON = json.JSONEncoder(sort_keys=True, separators=(",", ":"))

COMPARE_AND_DELETE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
""".strip()

COMPARE_AND_RENEW_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
""".strip()

RecordType = Literal["metadata", "signed-url", "file-id"]
_CACHEABLE_MEDIA_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "accept-language",
        "origin",
        "range",
        "referer",
        "user-agent",
    }
)


class RedisClient(Protocol):
    async def get(self, key: str) -> bytes | str | None: ...

    async def set(self, key: str, value: bytes | str, **kwargs: Any) -> Any: ...

    async def getex(self, key: str, *, ex: int) -> bytes | str | None: ...

    async def delete(self, key: str) -> Any: ...

    async def eval(
        self, script: str, key_count: int, key: str, *args: str | bytes
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class StableMediaMetadata:
    """Metadata safe for durable caching: deliberately no URL or local path."""

    platform: str
    media_id: str
    kind: MediaKind
    title: str | None = None
    duration_seconds: float | None = None
    width: int | None = None
    height: int | None = None
    item_count: int = 1
    album_order: tuple[int, ...] = ()
    provider: str | None = None

    def __post_init__(self) -> None:
        if not self.platform or not self.media_id:
            raise ValueError("stable metadata requires platform and media identity")
        if self.duration_seconds is not None and (
            not math.isfinite(self.duration_seconds) or self.duration_seconds < 0
        ):
            raise ValueError("metadata duration must be finite and non-negative")
        if self.width is not None and self.width <= 0:
            raise ValueError("metadata width must be positive")
        if self.height is not None and self.height <= 0:
            raise ValueError("metadata height must be positive")
        if self.item_count < 1:
            raise ValueError("metadata item count must be positive")


@dataclass(frozen=True, slots=True)
class CachedSignedURL:
    """Short-lived transport data kept apart from stable metadata."""

    url: str = field(repr=False)
    provider: str
    expires_at: float
    variant_id: str = "default"
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        parsed = urlsplit(self.url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError("cached media URL must use HTTP(S)")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("cached media URL must not contain credentials")
        if not self.provider or not self.variant_id:
            raise ValueError("signed URL requires provider and variant identity")
        if not math.isfinite(self.expires_at):
            raise ValueError("signed URL expiry must be finite")
        canonical_headers: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw_name, raw_value in self.headers:
            if not isinstance(raw_name, str) or not isinstance(raw_value, str):
                raise TypeError("cached media headers must be text")
            if (
                "\r" in raw_name
                or "\n" in raw_name
                or "\r" in raw_value
                or "\n" in raw_value
            ):
                raise ValueError("cached media headers must not contain newlines")
            name = raw_name.strip().lower()
            value = raw_value.strip()
            if name not in _CACHEABLE_MEDIA_HEADERS:
                raise ValueError("media header is not safe to cache")
            if name in seen:
                raise ValueError("duplicate media header is not safe to cache")
            seen.add(name)
            canonical_headers.append((name, value))
        object.__setattr__(self, "headers", tuple(canonical_headers))


@dataclass(frozen=True, slots=True)
class CachedDelivery:
    """One Telegram file identifier, scoped to its bot and output item key."""

    file_id: str
    telegram_type: str
    item_index: int = 0
    file_unique_id: str | None = None

    def __post_init__(self) -> None:
        if not self.file_id:
            raise ValueError("cached delivery requires a Telegram file_id")
        object.__setattr__(self, "telegram_type", MediaKind(self.telegram_type))
        if self.item_index < 0:
            raise ValueError("cached delivery item index must not be negative")


class _Deadline(NamedTuple):
    expires_at: float
    insertion: int
    key: str


class _ExpiringMap[T]:
    def __init__(self, clock: Any, limit: int | None = None) -> None:
        self._clock = clock
        self._limit = limit
        self._sequence = count()
        self._entries: dict[str, tuple[_Deadline, T]] = {}
        self._deadlines: list[_Deadline] = []

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key: str) -> T | None:
        self._prune(self._clock())
        entry = self._entries.get(key)
        return entry[1] if entry is not None else None

    def set(self, key: str, value: T, ttl: float) -> None:
        now = self._clock()
        self._prune(now)
        old = self._entries.get(key)
        if old is None and len(self._entries) == self._limit:
            del self._entries[heapq.heappop(self._deadlines).key]
        insertion = old[0].insertion if old else next(self._sequence)
        deadline = _Deadline(now + ttl, insertion, key)
        self._entries[key] = deadline, value
        heapq.heappush(self._deadlines, deadline)
        self._compact()

    def delete(self, key: str) -> None:
        self._entries.pop(key, None)
        self._compact()

    def _prune(self, now: float) -> None:
        while self._deadlines:
            deadline = self._deadlines[0]
            entry = self._entries.get(deadline.key)
            if entry is not None and entry[0] is deadline:
                if deadline.expires_at > now:
                    break
                del self._entries[deadline.key]
            heapq.heappop(self._deadlines)

    def _compact(self) -> None:
        if len(self._deadlines) > 2 * len(self._entries):
            self._deadlines = [deadline for deadline, _ in self._entries.values()]
            heapq.heapify(self._deadlines)


class RedisLeaseManager:
    """Redis lease whose release and renewal compare an unguessable owner token."""

    def __init__(
        self,
        redis: RedisClient,
        *,
        prefix: str = "media-cache",
        clock: Any = time.time,
    ) -> None:
        self._redis = redis
        self._prefix = prefix.rstrip(":")
        self._clock = clock

    async def acquire(self, key: str, *, ttl: float) -> str | None:
        ttl_ms = _ttl_milliseconds(ttl)
        owner = secrets.token_urlsafe(24)
        acquired = await self._redis.set(self._key(key), owner, nx=True, px=ttl_ms)
        return owner if acquired else None

    async def renew(self, key: str, owner: str, *, ttl: float) -> bool:
        ttl_ms = _ttl_milliseconds(ttl)
        renewed = await self._redis.eval(
            COMPARE_AND_RENEW_LUA,
            1,
            self._key(key),
            owner,
            str(ttl_ms),
        )
        return bool(renewed)

    async def release(self, key: str, owner: str) -> bool:
        released = await self._redis.eval(
            COMPARE_AND_DELETE_LUA,
            1,
            self._key(key),
            owner,
        )
        return bool(released)

    def _key(self, key: str) -> str:
        digest = hashlib.sha256(key.encode()).hexdigest()
        return f"{self._prefix}:lease:{digest}"


class MemoryLeaseManager:
    """Process-local lease fallback with the same owner and expiry rules."""

    def __init__(self, *, clock: Any = time.time) -> None:
        self._leases = _ExpiringMap[str](clock)

    @property
    def entry_count(self) -> int:
        return len(self._leases)

    async def acquire(self, key: str, *, ttl: float) -> str | None:
        _positive_ttl(ttl)
        if self._leases.get(key) is not None:
            return None
        owner = secrets.token_urlsafe(24)
        self._leases.set(key, owner, ttl)
        return owner

    async def renew(self, key: str, owner: str, *, ttl: float) -> bool:
        _positive_ttl(ttl)
        if not owner or self._leases.get(key) != owner:
            return False
        self._leases.set(key, owner, ttl)
        return True

    async def release(self, key: str, owner: str) -> bool:
        if not owner or self._leases.get(key) != owner:
            return False
        self._leases.delete(key)
        return True


class MediaCache:
    """Typed cache with distinct namespaces and lifetime policies."""

    def __init__(
        self,
        redis: RedisClient | None = None,
        *,
        prefix: str = "media-cache",
        transform_version: str = "pipeline-v1",
        metadata_ttl: int = STABLE_METADATA_TTL_SECONDS,
        signed_url_ttl: int = SIGNED_URL_TTL_SECONDS,
        delivery_ttl: int = TELEGRAM_FILE_ID_TTL_SECONDS,
        max_memory_entries: int = 2048,
        clock: Any = time.time,
    ) -> None:
        for ttl in (metadata_ttl, signed_url_ttl, delivery_ttl):
            _positive_ttl(ttl)
        if not transform_version:
            raise ValueError("transform version must not be empty")
        if max_memory_entries < 1:
            raise ValueError("memory cache size must be positive")
        self._redis = redis
        self._prefix = prefix.rstrip(":")
        self._transform_version = transform_version
        self._metadata_ttl = metadata_ttl
        self._signed_url_ttl = signed_url_ttl
        self._delivery_ttl = delivery_ttl
        self._clock = clock
        self._memory = _ExpiringMap[bytes](clock, max_memory_entries)
        self._leases: RedisLeaseManager | MemoryLeaseManager
        if redis is None:
            self._leases = MemoryLeaseManager(clock=clock)
        else:
            self._leases = RedisLeaseManager(redis, prefix=self._prefix, clock=clock)

    def record_key(
        self,
        record_type: RecordType,
        request: MediaRequest,
        *,
        bot_id: str | None = None,
        item_index: int = 0,
        variant_id: str = "default",
    ) -> str:
        if record_type == "file-id" and not bot_id:
            raise ValueError("Telegram file_id cache keys require bot_id")
        if item_index < 0:
            raise ValueError("cache item index must not be negative")
        scoped = _cache_scope_request(request)
        identity = {
            "request": request_cache_key(scoped),
            "transform": self._transform_version,
            "bot": bot_id if record_type == "file-id" else None,
            "item": item_index if record_type == "file-id" else None,
            "variant": variant_id if record_type == "signed-url" else None,
        }
        digest = hashlib.sha256(_KEY_JSON.encode(identity).encode()).hexdigest()
        return f"{self._prefix}:{CACHE_SCHEMA_VERSION}:{record_type}:{digest}"

    async def get_metadata(self, request: MediaRequest) -> StableMediaMetadata | None:
        return await self._read(
            self.record_key("metadata", request),
            StableMediaMetadata,
            required=("item_count", "album_order"),
            platform=request.platform,
            media_id=request.media_id,
        )

    async def put_metadata(
        self, request: MediaRequest, metadata: StableMediaMetadata
    ) -> None:
        if (
            metadata.platform != request.platform
            or metadata.media_id != request.media_id
        ):
            raise ValueError("metadata identity does not match the media request")
        await self._set(
            self.record_key("metadata", request),
            msgspec.json.encode(metadata),
            self._metadata_ttl,
        )

    async def get_signed_url(
        self, request: MediaRequest, *, variant_id: str = "default"
    ) -> CachedSignedURL | None:
        key = self.record_key("signed-url", request, variant_id=variant_id)
        return await self._read(
            key, CachedSignedURL, required=("headers",), variant_id=variant_id
        )

    async def put_signed_url(
        self, request: MediaRequest, signed_url: CachedSignedURL
    ) -> None:
        remaining = signed_url.expires_at - self._clock()
        if remaining <= 0:
            await self._delete(
                self.record_key("signed-url", request, variant_id=signed_url.variant_id)
            )
            return
        ttl = max(1, min(self._signed_url_ttl, math.ceil(remaining)))
        await self._set(
            self.record_key("signed-url", request, variant_id=signed_url.variant_id),
            msgspec.json.encode(signed_url),
            ttl,
        )

    async def get_delivery(
        self,
        request: MediaRequest,
        *,
        bot_id: str,
        item_index: int = 0,
    ) -> CachedDelivery | None:
        key = self.record_key("file-id", request, bot_id=bot_id, item_index=item_index)
        return await self._read(
            key, CachedDelivery, touch_ttl=self._delivery_ttl, item_index=item_index
        )

    async def put_delivery(
        self,
        request: MediaRequest,
        *,
        bot_id: str,
        delivery: CachedDelivery,
    ) -> None:
        await self._set(
            self.record_key(
                "file-id",
                request,
                bot_id=bot_id,
                item_index=delivery.item_index,
            ),
            msgspec.json.encode(delivery),
            self._delivery_ttl,
        )

    async def evict_delivery(
        self,
        request: MediaRequest,
        *,
        bot_id: str,
        item_index: int = 0,
    ) -> None:
        await self._delete(
            self.record_key("file-id", request, bot_id=bot_id, item_index=item_index)
        )

    async def acquire_lease(self, key: str, *, ttl: float) -> str | None:
        return await self._leases.acquire(key, ttl=ttl)

    async def renew_lease(self, key: str, owner: str, *, ttl: float) -> bool:
        return await self._leases.renew(key, owner, ttl=ttl)

    async def release_lease(self, key: str, owner: str) -> bool:
        return await self._leases.release(key, owner)

    async def _read[T](
        self,
        key: str,
        record_type: type[T],
        *,
        touch_ttl: int | None = None,
        required: tuple[str, ...] = (),
        **identity: str | int,
    ) -> T | None:
        payload = await self._get(key, touch_ttl=touch_ttl)
        if payload is None:
            return None
        try:
            data = msgspec.json.decode(payload)
            if (
                isinstance(data, dict)
                and identity.items() <= data.items()
                and all(field in data for field in required)
            ):
                record = msgspec.convert(data, type=record_type)
                if (
                    not isinstance(record, CachedSignedURL)
                    or record.expires_at > self._clock()
                ):
                    return record
        except ValueError:
            pass
        if self._redis is None:
            self._memory.delete(key)
        else:
            await self._redis.eval(COMPARE_AND_DELETE_LUA, 1, key, payload)
        return None

    async def _get(self, key: str, *, touch_ttl: int | None = None) -> bytes | None:
        if self._redis is not None:
            raw = (
                await self._redis.get(key)
                if touch_ttl is None
                else await self._redis.getex(key, ex=touch_ttl)
            )
            return raw.encode() if isinstance(raw, str) else raw
        payload = self._memory.get(key)
        if payload is not None and touch_ttl is not None:
            self._memory.set(key, payload, touch_ttl)
        return payload

    async def _set(self, key: str, payload: bytes, ttl: int) -> None:
        if self._redis is not None:
            await self._redis.set(key, payload, ex=ttl)
            return
        self._memory.set(key, payload, ttl)

    async def _delete(self, key: str) -> None:
        if self._redis is not None:
            await self._redis.delete(key)
            return
        self._memory.delete(key)


def _cache_scope_request(request: MediaRequest) -> MediaRequest:
    if request.auth_scope == "public" and request.caller_scope != "public":
        return replace(request, caller_scope="public")
    return request


def _positive_ttl(ttl: float) -> None:
    if not math.isfinite(ttl) or ttl <= 0:
        raise ValueError("cache TTL must be finite and positive")


def _ttl_milliseconds(ttl: float) -> int:
    _positive_ttl(ttl)
    return max(1, math.ceil(ttl * 1000))
