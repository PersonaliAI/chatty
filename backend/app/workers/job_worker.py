"""Redis Streams worker with explicit retry, bounded concurrency, non-blocking
delayed requeue, and dead-letter semantics."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping

logger = logging.getLogger("chatty.job_worker")


class JobConcurrencyBusy(RuntimeError):
    """Raised when a distributed job lock is held by another worker."""


class JobIdempotencyBusy(RuntimeError):
    """Raised when another worker is already executing the same job key."""


class PermanentJobError(ValueError):
    """Raised when retrying a job cannot change its outcome.

    Producers use this for malformed or policy-invalid payloads. The worker
    dead-letters these deliveries immediately while ordinary exceptions keep
    the bounded retry/backoff behavior used for transient outages.
    """


JobHandler = Callable[[Mapping[str, Any]], Any | Awaitable[Any]]


@dataclass(frozen=True)
class JobEnvelope:
    stream_id: str
    name: str
    payload: Mapping[str, Any]
    idempotency_key: str
    attempts: int = 0


class RedisStreamWorker:
    """Consume jobs using a Redis consumer group with bounded concurrency.

    A message is acknowledged only after its handler succeeds. Transient
    failures are scheduled for non-blocking delayed requeue (via a Redis ZSET
    when supported, or asynchronously without holding a concurrency slot);
    poison messages are copied to the dead-letter stream and acknowledged so
    they cannot block the group.
    """

    def __init__(
        self,
        client: Any,
        *,
        stream: str = "chatty:jobs",
        group: str = "chatty-workers",
        consumer: str = "worker-1",
        dead_letter_stream: str | None = None,
        delayed_queue_key: str | None = None,
        max_attempts: int = 5,
        max_concurrency: int = 8,
        pending_idle_ms: int = 60_000,
        recover_count: int = 10,
        retry_backoff_base_seconds: float = 0.0,
        retry_backoff_cap_seconds: float = 30.0,
        dedupe_ttl_seconds: int = 7 * 24 * 60 * 60,
        idempotency_lock_ttl_seconds: int = 60 * 60,
        concurrency_lock_ttl_seconds: int = 60 * 60,
        concurrency_lock_wait_seconds: float = 5.0,
        concurrency_busy_retry_delay_seconds: float = 1.0,
        handlers: Mapping[str, JobHandler] | None = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be positive")
        if pending_idle_ms < 0:
            raise ValueError("pending_idle_ms must be non-negative")
        if recover_count < 1:
            raise ValueError("recover_count must be positive")
        if retry_backoff_base_seconds < 0 or retry_backoff_cap_seconds < 0:
            raise ValueError("retry backoff values must be non-negative")
        if retry_backoff_cap_seconds < retry_backoff_base_seconds:
            raise ValueError("retry_backoff_cap_seconds must not be below the base")
        if dedupe_ttl_seconds < 1:
            raise ValueError("dedupe_ttl_seconds must be positive")
        if idempotency_lock_ttl_seconds < 1:
            raise ValueError("idempotency_lock_ttl_seconds must be positive")
        if concurrency_lock_ttl_seconds < 1 or concurrency_lock_wait_seconds < 0 or concurrency_busy_retry_delay_seconds < 0:
            raise ValueError("invalid concurrency lock settings")
        self.client = client
        self.stream = stream
        self.group = group
        self.consumer = consumer
        self.dead_letter_stream = dead_letter_stream or f"{stream}:dead-letter"
        self.delayed_queue_key = delayed_queue_key or f"{stream}:delayed"
        self.max_attempts = max_attempts
        self.max_concurrency = max_concurrency
        self.pending_idle_ms = pending_idle_ms
        self.recover_count = recover_count
        self.retry_backoff_base_seconds = retry_backoff_base_seconds
        self.retry_backoff_cap_seconds = retry_backoff_cap_seconds
        self.dedupe_ttl_seconds = dedupe_ttl_seconds
        self.idempotency_lock_ttl_seconds = idempotency_lock_ttl_seconds
        self.concurrency_lock_ttl_seconds = concurrency_lock_ttl_seconds
        self.concurrency_lock_wait_seconds = concurrency_lock_wait_seconds
        self.concurrency_busy_retry_delay_seconds = concurrency_busy_retry_delay_seconds
        self.handlers = dict(handlers or {})

    def _dedupe_key(self, job: JobEnvelope) -> str:
        digest = hashlib.sha256(
            f"{job.name}:{job.idempotency_key}".encode("utf-8")
        ).hexdigest()
        return f"chatty:jobs:done:{digest}"

    async def _already_succeeded(self, job: JobEnvelope) -> bool:
        getter = getattr(self.client, "get", None)
        if not callable(getter):
            return False
        return bool(await getter(self._dedupe_key(job)))

    async def _mark_succeeded(self, job: JobEnvelope) -> None:
        setter = getattr(self.client, "set", None)
        if not callable(setter):
            return
        await setter(self._dedupe_key(job), "1", ex=self.dedupe_ttl_seconds)

    def _processing_lock_key(self, job: JobEnvelope) -> str:
        digest = hashlib.sha256(
            f"{job.name}:{job.idempotency_key}".encode("utf-8")
        ).hexdigest()
        return f"chatty:jobs:processing:{digest}"

    async def _acquire_idempotency_lock(self, job: JobEnvelope) -> tuple[str, str] | None:
        setter = getattr(self.client, "set", None)
        if not callable(setter):
            return None
        lock_key = self._processing_lock_key(job)
        token = uuid.uuid4().hex
        acquired = await setter(
            lock_key, token, nx=True, ex=self.idempotency_lock_ttl_seconds
        )
        if not acquired:
            raise JobIdempotencyBusy(job.idempotency_key)
        return lock_key, token

    @staticmethod
    def _concurrency_lock_key(concurrency_key: str) -> str:
        digest = hashlib.sha256(concurrency_key.encode("utf-8")).hexdigest()
        return f"chatty:jobs:lock:{digest}"

    async def _acquire_concurrency_lock(self, job: JobEnvelope) -> tuple[str, str] | None:
        raw_key = str(job.payload.get("concurrency_key") or "").strip()
        setter = getattr(self.client, "set", None)
        if not raw_key or not callable(setter):
            return None
        lock_key = self._concurrency_lock_key(raw_key)
        token = uuid.uuid4().hex
        deadline = time.monotonic() + self.concurrency_lock_wait_seconds
        while True:
            acquired = await setter(
                lock_key,
                token,
                nx=True,
                ex=self.concurrency_lock_ttl_seconds,
            )
            if acquired:
                return lock_key, token
            if time.monotonic() >= deadline:
                raise JobConcurrencyBusy(f"concurrency lock is held for {raw_key}")
            await asyncio.sleep(0.25)

    async def _release_concurrency_lock(self, lock: tuple[str, str] | None) -> None:
        await self._release_token_lock(lock)

    async def _release_token_lock(self, lock: tuple[str, str] | None) -> None:
        if not lock:
            return
        lock_key, token = lock
        evaluator = getattr(self.client, "eval", None)
        if callable(evaluator):
            await evaluator(
                "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
                1,
                lock_key,
                token,
            )
            return
        getter = getattr(self.client, "get", None)
        deleter = getattr(self.client, "delete", None)
        if callable(getter) and callable(deleter) and await getter(lock_key) == token:
            await deleter(lock_key)

    async def ensure_group(self) -> None:
        try:
            await self.client.xgroup_create(
                name=self.stream, groupname=self.group, id="0", mkstream=True
            )
        except Exception as exc:
            # Redis reports BUSYGROUP when another replica already created it.
            if "BUSYGROUP" not in str(exc):
                raise

    @staticmethod
    def _decode(stream_id: str, fields: Mapping[str, Any]) -> JobEnvelope:
        name = str(fields.get("name") or "")
        key = str(fields.get("idempotency_key") or "")
        if not name or not key:
            raise ValueError("job is missing name or idempotency_key")
        raw_payload = fields.get("payload", "{}")
        payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
        if not isinstance(payload, dict):
            raise ValueError("job payload must be an object")
        return JobEnvelope(
            stream_id=stream_id,
            name=name,
            payload=payload,
            idempotency_key=key,
            attempts=int(fields.get("attempts", 0) or 0),
        )

    def _supports_delayed_zset(self) -> bool:
        return (
            callable(getattr(self.client, "zadd", None))
            and callable(getattr(self.client, "zrangebyscore", None))
            and callable(getattr(self.client, "zrem", None))
        )

    async def _promote_due_delayed_jobs(self) -> int:
        """Move any due jobs from the Redis ZSET delayed queue back to the main stream."""
        if not self._supports_delayed_zset():
            return 0
        now = time.time()
        due_items = await self.client.zrangebyscore(
            self.delayed_queue_key,
            "-inf",
            now,
            start=0,
            num=self.recover_count,
        )
        promoted = 0
        for raw_member in due_items or []:
            removed = await self.client.zrem(self.delayed_queue_key, raw_member)
            if not removed:
                continue
            try:
                envelope = json.loads(raw_member)
                fields = envelope.get("fields") if isinstance(envelope, dict) else None
                if isinstance(fields, dict):
                    await self.client.xadd(
                        self.stream, fields, maxlen=100_000, approximate=True
                    )
                    promoted += 1
            except Exception:
                logger.exception("Failed to promote delayed job back to stream")
        return promoted

    async def _requeue_with_delay(
        self,
        fields: dict[str, str],
        delay_seconds: float,
    ) -> None:
        """Requeue ``fields`` onto ``self.stream`` after ``delay_seconds``.

        Uses a non-blocking Redis ZSET when the client supports sorted sets so
        the worker never sleeps inline; falls back to an async wait (executed
        outside the concurrency semaphore) for minimal test doubles.
        """
        if delay_seconds > 0 and self._supports_delayed_zset():
            due_at = time.time() + delay_seconds
            member = json.dumps(
                {"nonce": uuid.uuid4().hex, "fields": fields},
                separators=(",", ":"),
            )
            await self.client.zadd(self.delayed_queue_key, {member: due_at})
            return

        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        await self.client.xadd(self.stream, fields, maxlen=100_000, approximate=True)

    async def _retry_or_dead_letter(
        self,
        job: JobEnvelope,
        error: Exception,
        *,
        delay_seconds: float = 0.0,
    ) -> None:
        attempts = job.attempts + 1
        fields = {
            "name": job.name,
            "payload": json.dumps(dict(job.payload), separators=(",", ":")),
            "idempotency_key": job.idempotency_key,
            "attempts": str(attempts),
            "last_error": str(error)[:500],
        }
        if attempts >= self.max_attempts:
            await self.client.xadd(
                self.dead_letter_stream, fields, maxlen=100_000, approximate=True
            )
        else:
            await self._requeue_with_delay(fields, delay_seconds)

    async def _read_pending(self) -> list[tuple[str, list[tuple[str, Mapping[str, Any]]]]]:
        """Claim a bounded batch of stale deliveries after a worker restart.

        Older Redis clients and the in-memory test doubles may not expose
        XAUTOCLAIM; in that case normal new-delivery processing still works.
        """
        autoclaim = getattr(self.client, "xautoclaim", None)
        if not callable(autoclaim):
            return []
        result = await autoclaim(
            self.stream,
            self.group,
            self.consumer,
            min_idle_time=self.pending_idle_ms,
            start_id="0-0",
            count=self.recover_count,
        )
        messages = result[1] if isinstance(result, (tuple, list)) and len(result) > 1 else []
        return [(self.stream, messages)] if messages else []

    async def _process_one(
        self,
        stream_id: str,
        fields: Mapping[str, Any],
        semaphore: asyncio.Semaphore,
    ) -> str:
        """Process a single stream message under bounded concurrency.

        Returns one of ``"succeeded"``, ``"retried"``, ``"dead_lettered"``, or
        ``"error"``. Note that any fallback retry delay runs AFTER releasing
        ``semaphore`` so delayed retries never starve active job slots.
        """
        failure_exc: Exception | None = None
        async with semaphore:
            try:
                job = self._decode(stream_id, fields)
                handler = self.handlers.get(job.name)
                if handler is None:
                    raise ValueError(f"no handler registered for {job.name}")
                if await self._already_succeeded(job):
                    await self.client.xack(self.stream, self.group, stream_id)
                    return "succeeded"
                processing_lock = await self._acquire_idempotency_lock(job)
                try:
                    lock = await self._acquire_concurrency_lock(job)
                    try:
                        result = handler(job.payload)
                        if inspect.isawaitable(result):
                            await result
                        await self._mark_succeeded(job)
                        await self.client.xack(self.stream, self.group, stream_id)
                        return "succeeded"
                    finally:
                        await self._release_concurrency_lock(lock)
                finally:
                    await self._release_token_lock(processing_lock)
            except Exception as exc:  # noqa: BLE001 - worker isolation boundary
                failure_exc = exc

        # Recovery / retry / dead-letter runs outside the execution semaphore
        assert failure_exc is not None
        try:
            job = self._decode(stream_id, fields)
        except Exception as decode_error:
            malformed_payload = {
                "raw_payload": str(fields.get("payload", ""))[:1_000],
                "decode_error": str(decode_error)[:500],
            }
            await self.client.xadd(
                self.dead_letter_stream,
                {
                    "name": str(fields.get("name") or "__malformed__")[:200],
                    "payload": json.dumps(malformed_payload, separators=(",", ":")),
                    "idempotency_key": str(fields.get("idempotency_key") or f"malformed:{stream_id}")[:200],
                    "attempts": str(self.max_attempts),
                    "last_error": str(failure_exc)[:500],
                },
                maxlen=100_000,
                approximate=True,
            )
            await self.client.xack(self.stream, self.group, stream_id)
            return "dead_lettered"

        try:
            if isinstance(failure_exc, PermanentJobError):
                dlq_fields = {
                    "name": job.name,
                    "payload": json.dumps(dict(job.payload), separators=(",", ":")),
                    "idempotency_key": job.idempotency_key,
                    "attempts": str(max(self.max_attempts, job.attempts + 1)),
                    "last_error": str(failure_exc)[:500],
                }
                await self.client.xadd(
                    self.dead_letter_stream,
                    dlq_fields,
                    maxlen=100_000,
                    approximate=True,
                )
                await self.client.xack(self.stream, self.group, stream_id)
                return "dead_lettered"

            if isinstance(failure_exc, (JobConcurrencyBusy, JobIdempotencyBusy)):
                busy_delay = min(
                    self.retry_backoff_cap_seconds,
                    self.concurrency_busy_retry_delay_seconds * (2 ** job.attempts),
                )
                requeue_fields = {
                    "name": job.name,
                    "payload": json.dumps(dict(job.payload), separators=(",", ":")),
                    "idempotency_key": job.idempotency_key,
                    "attempts": str(job.attempts),
                }
                await self._requeue_with_delay(requeue_fields, busy_delay)
                await self.client.xack(self.stream, self.group, stream_id)
                return "retried"

            retry_delay = 0.0
            if job.attempts + 1 < self.max_attempts:
                retry_delay = min(
                    self.retry_backoff_cap_seconds,
                    self.retry_backoff_base_seconds * (2 ** job.attempts),
                )
            await self._retry_or_dead_letter(job, failure_exc, delay_seconds=retry_delay)
            await self.client.xack(self.stream, self.group, stream_id)
            return "dead_lettered" if job.attempts + 1 >= self.max_attempts else "retried"
        except Exception:
            # Leave the original pending for a later recovery pass.
            logger.exception("job recovery failed for %s", stream_id)
            return "error"

    async def run_once(self, *, count: int = 10, block_ms: int = 1_000) -> dict[str, int]:
        await self._promote_due_delayed_jobs()
        rows = await self._read_pending()
        rows.extend(await self.client.xreadgroup(
            groupname=self.group,
            consumername=self.consumer,
            streams={self.stream: ">"},
            count=count,
            block=block_ms,
        ) or [])
        stats = {"received": 0, "succeeded": 0, "retried": 0, "dead_lettered": 0}
        batch: list[tuple[str, Mapping[str, Any]]] = []
        for _stream, messages in rows or []:
            for stream_id, fields in messages:
                batch.append((stream_id, fields))

        if not batch:
            return stats

        stats["received"] = len(batch)
        semaphore = asyncio.Semaphore(self.max_concurrency)
        outcomes = await asyncio.gather(
            *(self._process_one(stream_id, fields, semaphore) for stream_id, fields in batch)
        )
        for outcome in outcomes:
            if outcome in ("succeeded", "retried", "dead_lettered"):
                stats[outcome] += 1
        return stats

    async def run_forever(
        self,
        *,
        stop_event: asyncio.Event | None = None,
        count: int = 10,
        block_ms: int = 1_000,
    ) -> None:
        """Continuously process jobs until ``stop_event`` is set or cancelled."""
        shutdown = stop_event or asyncio.Event()
        while not shutdown.is_set():
            try:
                stats = await self.run_once(count=count, block_ms=block_ms)
                if stats["received"]:
                    logger.info("worker batch=%s", stats)
            except asyncio.CancelledError:
                logger.info("RedisStreamWorker cancelled; exiting cleanly")
                break
