"""Runnable Redis Streams worker for durable webhook deliveries.

Deploy this module as a separate process/service from the HTTP API. The API
only publishes to Redis; this process owns delivery, retries, and dead-letter
handling through :class:`RedisStreamWorker`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket

from app.workers.job_worker import PermanentJobError, RedisStreamWorker

logger = logging.getLogger("chatty.webhook_worker")


async def _deliver(payload: dict) -> None:
    # Import lazily so importing the worker module does not initialize the API
    # application's database/configuration graph in health checks or tests.
    from plugins.notifications import process_webhook_job

    delivered, error = await process_webhook_job(payload)
    if not delivered:
        raise RuntimeError(error or "webhook delivery failed")


async def _execute_flow(payload: dict) -> None:
    from app.core.clients import supabase
    from app.services.flow_runtime import execute_flow_job

    await execute_flow_job(supabase, payload)


async def _fanout_webhook(payload: dict) -> None:
    """Expand one widget event into durable per-subscription deliveries."""
    from plugins.notifications import enqueue_webhook_event
    from app.core.clients import supabase

    bot_id = str(payload.get("bot_id") or "").strip()
    event = str(payload.get("event") or "").strip()
    if not bot_id or not event:
        raise ValueError("webhook fan-out job is missing bot_id or event")
    await enqueue_webhook_event(
        supabase,
        bot_id=bot_id,
        event=event,
        session_id=str(payload.get("session_id") or ""),
        data=payload.get("data") if isinstance(payload.get("data"), dict) else {},
    )


async def _sync_woocommerce(payload: dict) -> None:
    bot_id = str(payload.get("bot_id") or "").strip()
    if not bot_id:
        raise ValueError("woocommerce sync job is missing bot_id")
    from app.services import woocommerce_service

    result = await woocommerce_service.run_woocommerce_sync_task(bot_id)
    if not result.get("success"):
        raise RuntimeError(result.get("error") or "WooCommerce sync failed")


async def _send_ticket_reply_email(payload: dict) -> None:
    """Deliver a human email reply outside the HTTP request lifecycle."""
    from app.services.email_service import send_ticket_reply_email

    result = await send_ticket_reply_email(
        to_email=str(payload.get("to_email") or ""),
        subject=str(payload.get("subject") or "Support Request"),
        body_text=str(payload.get("body_text") or ""),
        session_id=str(payload.get("session_id") or ""),
        bot_name=str(payload.get("bot_name") or "Chatty Support"),
        agent_name=str(payload.get("agent_name") or "Support Team"),
        in_reply_to_message_id=payload.get("in_reply_to_message_id"),
    )
    if not result.get("sent"):
        raise RuntimeError(result.get("error") or result.get("reason") or "ticket reply email failed")


async def _process_whatsapp_message(payload: dict) -> None:
    from app.routers.webhooks import process_whatsapp_job

    await process_whatsapp_job(payload)


async def _process_document_job(payload: dict) -> None:
    from app.workers.document_jobs import process_document_job

    await process_document_job(payload)


async def _process_crawl_job(payload: dict) -> None:
    from app.workers.crawl_jobs import process_crawl_job

    await process_crawl_job(payload)


async def _process_email_ticket_escalation(payload: dict) -> None:
    from app.workers.email_jobs import process_ticket_escalation

    await process_ticket_escalation(payload)


async def _process_widget_ticket_escalation(payload: dict) -> None:
    from app.workers.widget_jobs import process_ticket_escalation

    await process_ticket_escalation(payload)


async def _process_widget_unanswered(payload: dict) -> None:
    from app.workers.widget_jobs import process_unanswered

    await process_unanswered(payload)


async def _process_campaign_dispatch(payload: dict, *, redis_client=None) -> None:
    """Execute one planned campaign step with fail-closed delivery semantics.

    Web campaigns are intentionally delivered by the browser widget (which
    has the visitor session and targeting context), so a queued web step is a
    successful no-op. Provider channels must include a recipient and a real
    provider adapter; silently treating a missing destination as delivered is
    unacceptable for production automation.
    """
    bot_id = str(payload.get("bot_id") or "").strip()
    channel = str(payload.get("channel") or "").strip().lower()
    message = str(payload.get("message") or "").strip()

    async def mark(status: str, error: str | None = None) -> None:
        if not payload.get("delivery_idempotency_key"):
            return
        try:
            from app.core.clients import supabase
            from app.services.campaign_delivery_ledger import record_campaign_delivery
            await record_campaign_delivery(supabase, payload, status, error=error)
        except Exception as exc:  # ledger must never turn a provider success into a retry
            logger.warning(
                "campaign delivery ledger update failed error_type=%s",
                type(exc).__name__,
            )

    if not bot_id or not channel or not message:
        error = "campaign dispatch is missing bot_id, channel, or message"
        await mark("failed", error)
        raise PermanentJobError(error)

    if payload.get("quiet_hours") is not None:
        from app.services.campaign_runtime import campaign_is_active_now
        if not campaign_is_active_now({
            "is_active": True,
            "schedule_config": {"timezone": payload.get("timezone") or "UTC"},
            "safety_config": {"quiet_hours": payload.get("quiet_hours")},
        }):
            logger.info("campaign dispatch suppressed by quiet hours bot=%s campaign=%s", bot_id, payload.get("campaign_id"))
            await mark("suppressed", "quiet_hours")
            return
    if payload.get("enforce_campaign_state") and payload.get("campaign_id"):
        # Queued provider jobs must observe an operator pause/delete that
        # happened after scheduling. Database failures are allowed to raise so
        # the durable worker retries instead of sending blindly.
        from app.core.clients import supabase
        campaign_id = str(payload.get("campaign_id"))
        state = await asyncio.to_thread(lambda: supabase.table("chatty_campaigns").select(
            "is_active"
        ).eq("id", campaign_id).eq("bot_id", bot_id).maybe_single().execute())
        if not state.data or not bool(state.data.get("is_active")):
            logger.info(
                "campaign dispatch suppressed by campaign state bot=%s campaign=%s",
                bot_id,
                campaign_id,
            )
            await mark("suppressed", "campaign_paused")
            return
    if channel == "web":
        logger.info("campaign web step delegated to widget bot=%s campaign=%s", bot_id, payload.get("campaign_id"))
        return
    recipient = payload.get("recipient") if isinstance(payload.get("recipient"), dict) else {}
    if bool(payload.get("requires_consent", True)) and not bool(recipient.get("consent")):
        error = "campaign recipient consent is required"
        await mark("failed", error)
        raise PermanentJobError(error)
    if redis_client is not None:
        from app.services.campaign_delivery_guard import claim_campaign_frequency_cap

        allowed, cap_key = await claim_campaign_frequency_cap(redis_client, payload)
        if not allowed:
            logger.info("campaign dispatch suppressed by frequency cap bot=%s campaign=%s key=%s", bot_id, payload.get("campaign_id"), cap_key)
            await mark("suppressed", "frequency_cap")
            return
    try:
        if channel == "whatsapp":
            phone = str(recipient.get("phone") or recipient.get("whatsapp") or "").strip()
            if not phone:
                raise PermanentJobError("whatsapp campaign requires recipient.phone")
            from app.core.clients import supabase
            from app.services.whatsapp_service import send_whatsapp_message
            from app.core.crypto import decrypt_secret
            result = await asyncio.to_thread(lambda: supabase.table("chatty_bots").select(
                "whatsapp_phone_number_id, whatsapp_access_token"
            ).eq("id", bot_id).maybe_single().execute())
            bot = result.data or {}
            phone_number_id = str(bot.get("whatsapp_phone_number_id") or "").strip()
            access_token = decrypt_secret(str(bot.get("whatsapp_access_token") or "").strip())
            if not phone_number_id or not access_token:
                raise RuntimeError("whatsapp campaign provider is not configured")
            if not await send_whatsapp_message(phone_number_id, phone, message, access_token):
                raise RuntimeError("whatsapp campaign delivery failed")
        elif channel == "email":
            email = str(recipient.get("email") or "").strip()
            if not email:
                raise PermanentJobError("email campaign requires recipient.email")
            from app.services.email_service import send_campaign_email
            unsubscribe_url = ""
            lead_id = str(recipient.get("id") or "").strip()
            if lead_id:
                from app.core.config import CHATTY_BACKEND_URL
                from app.services.marketing_consent import make_unsubscribe_token
                token = make_unsubscribe_token(lead_id, email)
                unsubscribe_url = f"{CHATTY_BACKEND_URL.rstrip('/')}/api/marketing/unsubscribe?token={token}"
            result = await send_campaign_email(to_email=email, subject=str(payload.get("subject") or "Update from Chatty"), body_text=message, bot_name=str(payload.get("bot_name") or "Chatty"), unsubscribe_url=unsubscribe_url)
            if not result.get("sent"):
                raise RuntimeError(result.get("error") or result.get("reason") or "email campaign delivery failed")
        elif channel == "sms":
            phone = str(recipient.get("phone") or "").strip()
            if not phone:
                raise PermanentJobError("sms campaign requires recipient.phone")
            from app.services.sms_service import send_campaign_sms
            if not await send_campaign_sms(to=phone, body=message):
                raise RuntimeError("sms campaign delivery failed")
        else:
            raise PermanentJobError(f"unsupported campaign channel: {channel}")
    except Exception as exc:
        await mark("failed", str(exc))
        raise
    await mark("sent")


def _install_signal_handlers(stop_event: asyncio.Event) -> None:
    """Install SIGTERM/SIGINT handlers for graceful worker shutdown."""
    loop = asyncio.get_running_loop()

    def _request_stop(*_args) -> None:
        if not stop_event.is_set():
            logger.info("webhook worker received shutdown signal; finishing in-flight batch...")
            loop.call_soon_threadsafe(stop_event.set)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            try:
                signal.signal(sig, _request_stop)
            except (ValueError, OSError):
                pass


async def run(stop_event: asyncio.Event | None = None) -> None:
    queue_url = os.environ.get("CHATTY_JOB_QUEUE_URL", "").strip()
    if not queue_url:
        raise RuntimeError("CHATTY_JOB_QUEUE_URL is required for the webhook worker")

    try:
        from redis import asyncio as redis_asyncio
    except ImportError as exc:  # pragma: no cover - deployment dependency
        raise RuntimeError("The webhook worker requires the 'redis' package") from exc

    consumer = os.environ.get(
        "CHATTY_WORKER_CONSUMER",
        f"{socket.gethostname()}-{os.getpid()}",
    )
    stream = os.environ.get("CHATTY_WEBHOOK_STREAM", "chatty:webhooks")
    group = os.environ.get("CHATTY_WORKER_GROUP", "chatty-webhook-workers")
    max_attempts = int(os.environ.get("CHATTY_WORKER_MAX_ATTEMPTS", "5"))
    max_concurrency = int(os.environ.get("CHATTY_WORKER_MAX_CONCURRENCY", "8"))
    pending_idle_ms = int(os.environ.get("CHATTY_WORKER_PENDING_IDLE_MS", "60000"))
    recover_count = int(os.environ.get("CHATTY_WORKER_RECOVER_COUNT", "10"))
    retry_backoff_base_seconds = float(os.environ.get("CHATTY_WORKER_RETRY_BACKOFF_BASE_SECONDS", "1"))
    retry_backoff_cap_seconds = float(os.environ.get("CHATTY_WORKER_RETRY_BACKOFF_CAP_SECONDS", "30"))
    dedupe_ttl_seconds = int(os.environ.get("CHATTY_WORKER_DEDUPE_TTL_SECONDS", str(7 * 24 * 60 * 60)))
    concurrency_lock_ttl_seconds = int(os.environ.get("CHATTY_WORKER_CONCURRENCY_LOCK_TTL_SECONDS", str(60 * 60)))
    concurrency_lock_wait_seconds = float(os.environ.get("CHATTY_WORKER_CONCURRENCY_LOCK_WAIT_SECONDS", "5"))
    concurrency_busy_retry_delay_seconds = float(os.environ.get("CHATTY_WORKER_CONCURRENCY_BUSY_RETRY_DELAY_SECONDS", "1"))
    idempotency_lock_ttl_seconds = int(os.environ.get("CHATTY_WORKER_IDEMPOTENCY_LOCK_TTL_SECONDS", str(60 * 60)))
    client = redis_asyncio.from_url(queue_url, decode_responses=True)
    async def campaign_dispatch_handler(payload: dict) -> None:
        await _process_campaign_dispatch(payload, redis_client=client)

    worker = RedisStreamWorker(
        client,
        stream=stream,
        group=group,
        consumer=consumer,
        max_attempts=max_attempts,
        max_concurrency=max_concurrency,
        pending_idle_ms=pending_idle_ms,
        recover_count=recover_count,
        retry_backoff_base_seconds=retry_backoff_base_seconds,
        retry_backoff_cap_seconds=retry_backoff_cap_seconds,
        dedupe_ttl_seconds=dedupe_ttl_seconds,
        concurrency_lock_ttl_seconds=concurrency_lock_ttl_seconds,
        concurrency_lock_wait_seconds=concurrency_lock_wait_seconds,
        concurrency_busy_retry_delay_seconds=concurrency_busy_retry_delay_seconds,
        idempotency_lock_ttl_seconds=idempotency_lock_ttl_seconds,
        handlers={
            "webhook.deliver": _deliver,
            "flow.execute": _execute_flow,
            "webhook.fanout": _fanout_webhook,
            "woocommerce.sync": _sync_woocommerce,
            "email.ticket_reply": _send_ticket_reply_email,
            "email.ticket_escalation": _process_email_ticket_escalation,
            "widget.ticket_escalation": _process_widget_ticket_escalation,
            "widget.unanswered": _process_widget_unanswered,
            "campaign.dispatch": campaign_dispatch_handler,
            "whatsapp.message": _process_whatsapp_message,
            "documents.index_folder": _process_document_job,
            "documents.index_file": _process_document_job,
            "crawl.pages": _process_crawl_job,
            "crawl.scheduled": _process_crawl_job,
        },
    )
    await worker.ensure_group()
    shutdown = stop_event or asyncio.Event()
    if stop_event is None:
        _install_signal_handlers(shutdown)
    logger.info(
        "webhook worker started stream=%s group=%s consumer=%s max_concurrency=%d",
        stream, group, consumer, max_concurrency,
    )
    try:
        while not shutdown.is_set():
            try:
                stats = await worker.run_once()
                if stats["received"]:
                    logger.info("webhook worker batch=%s", stats)
            except asyncio.CancelledError:
                logger.info("webhook worker cancelled; shutting down cleanly")
                break
    finally:
        await client.aclose()
        logger.info("webhook worker stopped cleanly")


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover - exercised in deployment
    main()
