"""API Router for WAHA Integration, Session QR Pairing, and Anti-Ban Engine."""

from __future__ import annotations

import hmac
import logging
import os
from typing import Any, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel

from app.core.clients import supabase
from app.core.crypto import decrypt_secret, encrypt_secret, is_encrypted_secret
from app.core.db import run_db
from app.core.deps import require_user
from app.core.permissions import verify_bot_permission
from app.core.ssrf import UnsafeURLError
from app.services.omnichannel.config_store import update_bot_omnichannel_safe
from app.services.omnichannel.models import ChannelType, InboundMessage
from app.services.omnichannel.pipeline import OmnichannelPipeline
from app.services.waha import (
    _waha_services_cache,
    get_waha_service_for_bot,
)
from app.services.waha.client import validate_waha_endpoint

logger = logging.getLogger("chatty.routers.waha")

router = APIRouter(tags=["waha"])


class WahaConfigPayload(BaseModel):
    bot_id: str
    provider: str = "waha"  # "official" or "waha"
    waha_endpoint: str
    waha_api_key: Optional[str] = None
    waha_session_name: Optional[str] = None
    sim_age_days: int = 1
    typing_presence_enabled: bool = True
    opt_out_shield_enabled: bool = True
    daily_cap: Optional[int] = 20
    window_start_hour: int = 8
    window_end_hour: int = 21


def _extract_waha_session_name(bot: dict[str, Any]) -> str:
    omni_cfg = bot.get("omnichannel_config") or {}
    waha_cfg = omni_cfg.get("waha") or {}
    bot_id = str(bot.get("id") or "")
    return (
        str(waha_cfg.get("session_name") or "").strip()
        or str(bot.get("waha_session_name") or "").strip()
        or (f"bot_{bot_id[:8]}" if bot_id else "")
    )


def _extract_waha_api_key_decrypted(bot: dict[str, Any]) -> str:
    omni_cfg = bot.get("omnichannel_config") or {}
    waha_cfg = omni_cfg.get("waha") or {}
    raw = str(waha_cfg.get("api_key") or bot.get("waha_api_key") or "").strip()
    if not raw:
        return ""
    return decrypt_secret(raw).strip()


@router.get("/api/integrations/waha/status")
async def get_waha_status(
    bot_id: str = Query(...),
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Check live status of the bot's WAHA session, including QR code if pending scan."""
    await verify_bot_permission(bot_id, user, "integrations")
    bot_res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", bot_id).limit(1).execute())
    if not bot_res.data:
        raise HTTPException(status_code=404, detail="Bot not found")

    bot = bot_res.data[0]
    service = get_waha_service_for_bot(bot)
    try:
        await validate_waha_endpoint(service.config.waha_endpoint)
        session_status = await service.client.get_session_status(service.config.waha_session_name)
    except UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid WAHA endpoint: {exc}") from exc

    warmup_stats = service.warmup.get_stats()

    return {
        "ok": True,
        "session": session_status.model_dump(),
        "anti_ban": {
            "warmup": warmup_stats,
            "pacing_enabled": service.config.pacing.typing_presence_enabled,
            "spinning_window": service.config.spinning.window_size,
            "opt_out_shield": service.config.opt_out_shield_enabled,
        },
        "provider": service.config.provider,
    }


@router.post("/api/integrations/waha/session/start")
async def start_waha_session(
    payload: dict[str, str],
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Start or reboot a WAHA NOWEB session to initiate QR pairing."""
    bot_id = payload.get("bot_id")
    if not bot_id:
        raise HTTPException(status_code=400, detail="bot_id required")

    await verify_bot_permission(bot_id, user, "integrations")
    bot_res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", bot_id).limit(1).execute())
    if not bot_res.data:
        raise HTTPException(status_code=404, detail="Bot not found")

    bot = bot_res.data[0]
    service = get_waha_service_for_bot(bot)
    try:
        await validate_waha_endpoint(service.config.waha_endpoint)
        started = await service.client.start_session(service.config.waha_session_name)
    except UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid WAHA endpoint: {exc}") from exc
    if not started:
        raise HTTPException(status_code=502, detail="Failed to start WAHA session on server")

    # Fetch status immediately after starting
    status = await service.client.get_session_status(service.config.waha_session_name)
    return {"ok": True, "session": status.model_dump()}


@router.post("/api/integrations/waha/session/stop")
async def stop_waha_session(
    payload: dict[str, str],
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Stop/disconnect WAHA WhatsApp session."""
    bot_id = payload.get("bot_id")
    if not bot_id:
        raise HTTPException(status_code=400, detail="bot_id required")

    await verify_bot_permission(bot_id, user, "integrations")
    bot_res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", bot_id).limit(1).execute())
    if not bot_res.data:
        raise HTTPException(status_code=404, detail="Bot not found")

    bot = bot_res.data[0]
    service = get_waha_service_for_bot(bot)
    try:
        await validate_waha_endpoint(service.config.waha_endpoint)
        stopped = await service.client.stop_session(service.config.waha_session_name)
    except UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid WAHA endpoint: {exc}") from exc
    return {"ok": stopped}


@router.post("/api/integrations/waha/config")
async def save_waha_config(
    payload: WahaConfigPayload,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Update WAHA endpoint and anti-ban knobs in bot's configuration."""
    await verify_bot_permission(payload.bot_id, user, "integrations")

    try:
        validated_endpoint = await validate_waha_endpoint(payload.waha_endpoint)
    except UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid WAHA endpoint: {exc}") from exc

    # Fetch existing omnichannel_config and bot owner so authorized non-owner admins persist updates
    bot_res = await run_db(
        lambda: supabase.table("chatty_bots")
        .select("user_id, omnichannel_config")
        .eq("id", payload.bot_id)
        .limit(1)
        .execute()
    )
    if not bot_res.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot_row = bot_res.data[0]
    omni_cfg = bot_row.get("omnichannel_config") or {}
    existing_waha = omni_cfg.get("waha") or {}

    raw_api_key = (payload.waha_api_key or "").strip()
    if raw_api_key:
        stored_api_key: Optional[str] = (
            raw_api_key if is_encrypted_secret(raw_api_key) else encrypt_secret(raw_api_key)
        )
    else:
        stored_api_key = existing_waha.get("api_key")

    session_name = (payload.waha_session_name or "").strip() or f"bot_{payload.bot_id[:8]}"
    waha_dict = {
        "provider": payload.provider,
        "endpoint": validated_endpoint,
        "api_key": stored_api_key,
        "session_name": session_name,
        "opt_out_shield_enabled": payload.opt_out_shield_enabled,
        "pacing": {
            "typing_presence_enabled": payload.typing_presence_enabled,
            "window_start_hour": payload.window_start_hour,
            "window_end_hour": payload.window_end_hour,
        },
        "warmup": {
            "sim_age_days": payload.sim_age_days,
            "daily_cap": payload.daily_cap,
            "auto_warmup_enabled": True,
        },
    }

    omni_cfg["waha"] = waha_dict

    updates = {
        "whatsapp_provider": payload.provider,
        "omnichannel_config": omni_cfg,
    }

    owner_user_id = bot_row.get("user_id") or user["auth_user_id"]
    await update_bot_omnichannel_safe(supabase, payload.bot_id, updates, user_id=owner_user_id)
    # Evict cached service so updated endpoint/key apply immediately
    _waha_services_cache.pop(payload.bot_id, None)

    safe_response_cfg = {k: v for k, v in waha_dict.items() if k != "api_key"}
    safe_response_cfg["api_key_configured"] = bool(stored_api_key)
    return {"ok": True, "config": safe_response_cfg}


async def _resolve_waha_webhook_bot(
    *,
    session: str,
    bot_id: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Strictly match a WAHA bot by explicit bot_id and/or session name.

    Never falls back to an arbitrary tenant row.
    """
    if bot_id:
        res = await run_db(
            lambda: supabase.table("chatty_bots")
            .select("*")
            .eq("id", bot_id)
            .eq("whatsapp_provider", "waha")
            .limit(1)
            .execute()
        )
        if not res.data:
            return None
        candidate = res.data[0]
        expected_session = _extract_waha_session_name(candidate)
        if session and expected_session and session != expected_session:
            return None
        return candidate

    if not session:
        return None

    res = await run_db(
        lambda: supabase.table("chatty_bots")
        .select("*")
        .eq("whatsapp_provider", "waha")
        .execute()
    )
    for candidate in res.data or []:
        if _extract_waha_session_name(candidate) == session:
            return candidate
    return None


@router.post("/webhook/waha")
async def waha_inbound_webhook(
    request: Request,
    bot_id: Optional[str] = Query(None),
    x_api_key: Optional[str] = Header(None, alias="x-api-key"),
) -> dict[str, Any]:
    """
    Handle inbound message webhooks dispatched from WAHA container.
    Authenticates fail-closed via HMAC constant-time comparison on ``x-api-key``
    and matches the target bot strictly by ``bot_id`` / ``session``.
    """
    supplied_key = (x_api_key or "").strip()
    if not supplied_key:
        raise HTTPException(status_code=401, detail="Missing x-api-key header")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    event = body.get("event")
    session = str(body.get("session") or "").strip()
    payload = body.get("payload") or {}

    bot = await _resolve_waha_webhook_bot(session=session, bot_id=bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="No matching WAHA bot found")

    expected_secret = (
        _extract_waha_api_key_decrypted(bot)
        or os.environ.get("WAHA_WEBHOOK_SECRET", "").strip()
    )
    if not expected_secret:
        raise HTTPException(
            status_code=403,
            detail="WAHA webhook authentication is not configured for this bot",
        )
    if not hmac.compare_digest(supplied_key, expected_secret):
        raise HTTPException(status_code=403, detail="Invalid WAHA webhook API key")

    # Ignore non-message events (like presence, group updates, ack)
    if event != "message":
        return {"ok": True, "ignored_event": event}

    # Extract sender, text, and chat details
    frm = str(payload.get("from") or "")
    if "@c.us" in frm:
        sender_phone = frm.replace("@c.us", "")
    elif "@s.whatsapp.net" in frm:
        sender_phone = frm.replace("@s.whatsapp.net", "")
    else:
        sender_phone = frm

    text = str(payload.get("body") or "").strip()
    msg_id = str(payload.get("id") or "")
    from_me = bool(payload.get("fromMe"))

    # Ignore messages sent by ourselves
    if from_me or not sender_phone:
        return {"ok": True, "ignored": "from_me"}

    service = get_waha_service_for_bot(bot)

    # Anti-ban Opt-out / DNC shield check
    if service.is_opt_out_request(text):
        logger.info("Opt-out keyword detected; confirming DNC shield")
        try:
            await service.client.send_text(
                session_name=service.config.waha_session_name,
                chat_id=frm,
                text="You have been unsubscribed from automated messages. Text START to resume anytime.",
            )
        except Exception:
            pass
        return {"ok": True, "opt_out": True}

    # Normalize into InboundMessage contract
    normalized = InboundMessage(
        channel=ChannelType.WHATSAPP,
        sender_id=sender_phone,
        recipient_id=session or _extract_waha_session_name(bot),
        text=text,
        message_id=msg_id,
        sender_name=str((payload.get("_data") or {}).get("notifyName") or sender_phone),
    )

    owner_res = await run_db(
        lambda: supabase.table("users").select("*").eq("auth_user_id", bot["user_id"]).limit(1).execute()
    )
    owner_user = owner_res.data[0] if owner_res.data else {}

    # Deliver to Chatty Omnichannel Pipeline
    pipeline = OmnichannelPipeline()
    result = await pipeline.process_inbound(
        message=normalized,
        bot=bot,
        owner_user=owner_user,
        access_token=None,
    )

    return {"ok": True, "result": result}
