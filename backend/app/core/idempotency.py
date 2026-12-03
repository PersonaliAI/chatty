"""Enterprise Request Idempotency Middleware and Cache.

Prevents duplicate execution of state-mutating requests (payments, message
dispatches, lead captures, refunds, webhooks) when retried by network drops
or aggressive client retries.

Security & Standards Compliance:
  * Headers: ``Idempotency-Key`` or ``X-Idempotency-Key``
  * Strict Principal Isolation: Cache keys are scoped by SHA-256 fingerprint of
    the caller's credentials (``Authorization``, ``X-API-Key``,
    ``X-Chatty-Visitor``, ``chatty_visitor`` cookie — distinct for anonymous vs
    authenticated callers), HTTP method, request path, and Idempotency-Key.
  * Payload Conflict Detection: Stores SHA-256 of the request body; reusing an
    Idempotency-Key with a different payload returns ``HTTP 422``.
  * Never caches ``401``, ``403``, ``5xx``, or ``text/event-stream`` responses.
  * Bounded LRU in-memory cache (max 2,000 entries, max 256 KB body) plus
    optional Redis backing when ``CHATTY_JOB_QUEUE_URL`` is configured.
  * Status 409 Conflict when an identical key is currently in-flight.
  * Replayed responses carry ``Idempotent-Replayed: true``.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import asdict, dataclass
import functools
import hashlib
import json
import logging
import os
import time
from typing import Any, Optional

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response as StarletteResponse

logger = logging.getLogger("chatty.idempotency")

IDEMPOTENCY_TTL_SECONDS = int(os.environ.get("IDEMPOTENCY_TTL_SECONDS", "86400"))  # 24 hours
IDEMPOTENCY_MAX_ENTRIES = int(os.environ.get("IDEMPOTENCY_MAX_ENTRIES", "2000"))
IDEMPOTENCY_MAX_BODY_BYTES = int(os.environ.get("IDEMPOTENCY_MAX_BODY_BYTES", str(256 * 1024)))
_IN_FLIGHT_STALE_SECONDS = 60

_HOP_BY_HOP_HEADERS = frozenset({
    "content-length",
    "content-encoding",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "set-cookie",
})


@dataclass
class IdempotencyRecord:
    status: str  # "in_flight" | "completed"
    created_at: float
    status_code: Optional[int] = None
    headers: Optional[dict[str, str]] = None
    body: Optional[str] = None
    request_hash: Optional[str] = None


_IDEMPOTENCY_FINGERPRINT_SALT = b"chatty-idempotency-principal-v1"
_IDEMPOTENCY_KDF_ITERATIONS = 200_000


@functools.lru_cache(maxsize=2048)
def _derive_principal_digest(material: str) -> str:
    """Derive a collision-resistant 128-bit hex principal fingerprint using
    PBKDF2-HMAC-SHA256 (cached per process so repeat requests are O(1))."""
    return hashlib.pbkdf2_hmac(
        "sha256",
        material.encode("utf-8"),
        _IDEMPOTENCY_FINGERPRINT_SALT,
        _IDEMPOTENCY_KDF_ITERATIONS,
        dklen=16,
    ).hex()


def _principal_fingerprint(request: Request) -> str:
    """Compute a tenant/principal-scoped fingerprint so two principals can never
    collide on or read each other's cached idempotency entries."""
    auth = (request.headers.get("authorization") or "").strip()
    api_key = (request.headers.get("x-api-key") or "").strip()
    visitor_hdr = (request.headers.get("x-chatty-visitor") or "").strip()
    visitor_cookie = (request.cookies.get("chatty_visitor") or "").strip()
    if not visitor_cookie:
        for cookie_name, cookie_val in sorted(request.cookies.items()):
            if cookie_name.startswith("chatty_visitor_") and cookie_val:
                visitor_cookie = f"{cookie_name}={cookie_val.strip()}"
                break

    if any((auth, api_key, visitor_hdr, visitor_cookie)):
        raw = f"auth:{auth}|key:{api_key}|vhdr:{visitor_hdr}|vcookie:{visitor_cookie}"
        digest = _derive_principal_digest(raw)
        return f"auth:{digest}"

    from app.core.security import _client_ip

    client_ip = _client_ip(request)
    digest = hashlib.sha256(f"anon:{client_ip}".encode("utf-8")).hexdigest()[:32]
    return f"anon:{digest}"


def build_idempotency_key(request: Request, idem_key: str) -> str:
    """Build a principal-, method-, and path-scoped composite idempotency key."""
    principal = _principal_fingerprint(request)
    key_digest = hashlib.sha256(idem_key.encode("utf-8")).hexdigest()[:32]
    return f"idem:{principal}:{request.method.upper()}:{request.url.path}:{key_digest}"


class IdempotencyStore:
    """Bounded LRU in-memory store with optional Redis backing when
    ``CHATTY_JOB_QUEUE_URL`` is configured."""

    def __init__(
        self,
        ttl: int = IDEMPOTENCY_TTL_SECONDS,
        *,
        max_entries: int = IDEMPOTENCY_MAX_ENTRIES,
        max_body_bytes: int = IDEMPOTENCY_MAX_BODY_BYTES,
        redis_url: Optional[str] = None,
        redis_client: Any = None,
    ) -> None:
        self.ttl = ttl
        self.max_entries = max(1, int(max_entries))
        self.max_body_bytes = max(1, int(max_body_bytes))
        self._cache: OrderedDict[str, IdempotencyRecord] = OrderedDict()
        self._lock = asyncio.Lock()
        self._last_prune = time.time()
        self._explicit_redis_url = redis_url
        self._redis_client = redis_client
        self._redis_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_redis(self) -> Any:
        if self._redis_client is not None:
            # Guard against reused client across closed/different event loops
            try:
                current_loop = asyncio.get_running_loop()
            except RuntimeError:
                return self._redis_client
            if self._redis_loop is None or self._redis_loop is current_loop:
                return self._redis_client
            return None

        url = (
            self._explicit_redis_url
            if self._explicit_redis_url is not None
            else os.environ.get("CHATTY_JOB_QUEUE_URL", "").strip()
        )
        if not url:
            return None
        try:
            from redis import asyncio as redis_asyncio

            self._redis_loop = asyncio.get_running_loop()
            self._redis_client = redis_asyncio.from_url(url, decode_responses=True)
            return self._redis_client
        except Exception:
            logger.debug("Redis idempotency backend unavailable; using in-memory LRU cache")
            return None

    def _serialize(self, rec: IdempotencyRecord) -> str:
        return json.dumps(asdict(rec), separators=(",", ":"))

    def _deserialize(self, raw: str) -> Optional[IdempotencyRecord]:
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                return None
            return IdempotencyRecord(
                status=str(data.get("status") or ""),
                created_at=float(data.get("created_at") or 0.0),
                status_code=data.get("status_code"),
                headers=data.get("headers"),
                body=data.get("body"),
                request_hash=data.get("request_hash"),
            )
        except Exception:
            return None

    def _evict_lru_locked(self) -> None:
        while len(self._cache) >= self.max_entries:
            self._cache.popitem(last=False)

    async def _prune_expired(self) -> None:
        now = time.time()
        if now - self._last_prune < 300:  # prune every 5 minutes
            return
        self._last_prune = now
        expired_keys = [k for k, rec in self._cache.items() if now - rec.created_at > self.ttl]
        for k in expired_keys:
            self._cache.pop(k, None)

    async def get(self, key: str) -> Optional[IdempotencyRecord]:
        redis_client = self._get_redis()
        if redis_client is not None:
            try:
                raw = await redis_client.get(key)
                if raw:
                    rec = self._deserialize(raw)
                    if rec is not None:
                        return rec
            except Exception:
                logger.warning("Redis idempotency get failed; falling back to memory", exc_info=True)

        async with self._lock:
            await self._prune_expired()
            rec = self._cache.get(key)
            if rec is None:
                return None
            if time.time() - rec.created_at > self.ttl:
                self._cache.pop(key, None)
                return None
            self._cache.move_to_end(key)
            return rec

    async def start(self, key: str, request_hash: Optional[str] = None) -> bool:
        """Atomically set key to in_flight. Returns True if successfully acquired."""
        record = IdempotencyRecord(
            status="in_flight",
            created_at=time.time(),
            request_hash=request_hash,
        )
        redis_client = self._get_redis()
        if redis_client is not None:
            try:
                acquired = await redis_client.set(
                    key,
                    self._serialize(record),
                    nx=True,
                    ex=_IN_FLIGHT_STALE_SECONDS,
                )
                return bool(acquired)
            except Exception:
                logger.warning("Redis idempotency start failed; falling back to memory", exc_info=True)

        async with self._lock:
            await self._prune_expired()
            now = time.time()
            existing = self._cache.get(key)
            if existing is not None:
                if now - existing.created_at > self.ttl:
                    self._cache.pop(key, None)
                elif existing.status == "in_flight":
                    if now - existing.created_at > _IN_FLIGHT_STALE_SECONDS:
                        self._cache[key] = record
                        self._cache.move_to_end(key)
                        return True
                    return False  # still in flight
                else:
                    return False  # already completed
            self._evict_lru_locked()
            self._cache[key] = record
            self._cache.move_to_end(key)
            return True

    async def complete(
        self,
        key: str,
        status_code: int,
        headers: dict[str, str],
        body: str,
        request_hash: Optional[str] = None,
    ) -> None:
        if len(body.encode("utf-8")) > self.max_body_bytes:
            await self.clear(key)
            return

        safe_headers = {
            k: v
            for k, v in headers.items()
            if k.lower() not in _HOP_BY_HOP_HEADERS
        }
        record = IdempotencyRecord(
            status="completed",
            created_at=time.time(),
            status_code=status_code,
            headers=safe_headers,
            body=body,
            request_hash=request_hash,
        )

        redis_client = self._get_redis()
        if redis_client is not None:
            try:
                await redis_client.set(key, self._serialize(record), ex=self.ttl)
                return
            except Exception:
                logger.warning("Redis idempotency complete failed; falling back to memory", exc_info=True)

        async with self._lock:
            if key not in self._cache:
                self._evict_lru_locked()
            self._cache[key] = record
            self._cache.move_to_end(key)

    async def clear(self, key: str) -> None:
        redis_client = self._get_redis()
        if redis_client is not None:
            try:
                await redis_client.delete(key)
            except Exception:
                logger.warning("Redis idempotency clear failed", exc_info=True)
        async with self._lock:
            self._cache.pop(key, None)


_global_idempotency_store = IdempotencyStore()


def get_idempotency_store() -> IdempotencyStore:
    return _global_idempotency_store


class IdempotencyMiddleware(BaseHTTPMiddleware):
    """FastAPI/Starlette middleware enforcing principal-scoped Idempotency-Key on mutating requests."""

    _MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
    _UNCACHEABLE_STATUSES = {401, 403}

    async def dispatch(self, request: Request, call_next):
        if request.method not in self._MUTATING_METHODS:
            return await call_next(request)

        idem_key = (
            request.headers.get("idempotency-key")
            or request.headers.get("x-idempotency-key")
            or ""
        ).strip()
        if not idem_key:
            return await call_next(request)

        body_bytes = await request.body()
        request_hash = hashlib.sha256(body_bytes).hexdigest()

        composite_key = build_idempotency_key(request, idem_key)
        store = get_idempotency_store()

        existing = await store.get(composite_key)
        if existing:
            if existing.request_hash and existing.request_hash != request_hash:
                logger.warning("Idempotency payload mismatch on %s", request.url.path)
                return JSONResponse(
                    status_code=422,
                    content={
                        "detail": "Idempotency-Key has already been used with a different request payload."
                    },
                )
            if existing.status == "in_flight":
                logger.warning("Idempotency conflict on %s", request.url.path)
                return JSONResponse(
                    status_code=409,
                    content={
                        "detail": "A request with this Idempotency-Key is currently processing. Please retry shortly."
                    },
                    headers={"Retry-After": "2"},
                )
            if existing.status == "completed":
                logger.info("Idempotent replay served on %s", request.url.path)
                headers = dict(existing.headers or {})
                headers["Idempotent-Replayed"] = "true"
                return StarletteResponse(
                    content=existing.body or "",
                    status_code=existing.status_code or 200,
                    headers=headers,
                    media_type=headers.get("content-type", "application/json"),
                )

        acquired = await store.start(composite_key, request_hash=request_hash)
        if not acquired:
            existing = await store.get(composite_key)
            if existing and existing.request_hash and existing.request_hash != request_hash:
                return JSONResponse(
                    status_code=422,
                    content={
                        "detail": "Idempotency-Key has already been used with a different request payload."
                    },
                )
            return JSONResponse(
                status_code=409,
                content={"detail": "Concurrent request in progress with this Idempotency-Key."},
                headers={"Retry-After": "2"},
            )

        try:
            response = await call_next(request)

            content_type = (
                response.headers.get("content-type")
                or getattr(response, "media_type", "")
                or ""
            ).lower()

            # Never cache auth failures, server errors, or SSE streams
            if (
                response.status_code in self._UNCACHEABLE_STATUSES
                or response.status_code >= 500
                or "text/event-stream" in content_type
            ):
                await store.clear(composite_key)
                return response

            response_chunks = [chunk async for chunk in response.body_iterator]
            raw_body = b"".join(response_chunks)
            response_headers = dict(response.headers)

            if len(raw_body) <= store.max_body_bytes:
                response_body = raw_body.decode("utf-8", errors="replace")
                await store.complete(
                    composite_key,
                    status_code=response.status_code,
                    headers=response_headers,
                    body=response_body,
                    request_hash=request_hash,
                )
            else:
                await store.clear(composite_key)

            return StarletteResponse(
                content=raw_body,
                status_code=response.status_code,
                headers=response_headers,
                media_type=response.media_type,
            )

        except Exception:
            await store.clear(composite_key)
            raise
