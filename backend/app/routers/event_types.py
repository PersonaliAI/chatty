"""Event Types & Advanced Booking Router (/api/bots/{bot_id}/event-types/* and /api/booking/*)."""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlparse

import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.core.clients import supabase
from app.core.config import (
    ALLOWED_ORIGINS,
    CHATTY_BACKEND_URL,
    CHATTY_FRONTEND_URL,
    require_function_secret,
)
from app.core.db import run_db
from app.core.deps import get_user_by_auth_id, require_user, verify_supabase_jwt
from app.core.permissions import verify_bot_permission
from app.services.booking import (
    EventTypesService,
    AvailabilityService,
    ReservationService,
    BookingGDPRService,
    BookingPaymentService,
    BookingFlowTriggerService,
    EventTypeCreate,
    EventTypeUpdate,
    BookingConfirmRequest,
    BookingRescheduleRequest,
    BookingCancelRequest,
    GDPRScrubRequest,
)

logger = logging.getLogger("chatty.routers.event_types")

router = APIRouter(tags=["Booking & Event Types"])

# Service instances initialized with standard clients
event_service = EventTypesService(supabase, run_db)
availability_service = AvailabilityService(supabase, run_db)
reservation_service = ReservationService(supabase, run_db)
gdpr_service = BookingGDPRService(supabase, run_db)
payment_service = BookingPaymentService(supabase, run_db)
flow_service = BookingFlowTriggerService(supabase)

BOOKING_TOKEN_TTL_SECONDS = 30 * 24 * 3600  # 30 days


def mint_booking_token(bot_id: str, meeting_id: str, attendee_email: str) -> str:
    """Mint a short-lived signed capability token scoped to a single booking."""
    secret = require_function_secret()
    payload = {
        "purpose": "booking_manage",
        "bot_id": str(bot_id),
        "meeting_id": str(meeting_id),
        "email": (attendee_email or "").strip().lower(),
        "exp": int(time.time()) + BOOKING_TOKEN_TTL_SECONDS,
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def verify_booking_token(token: str, bot_id: str, meeting_id: str) -> dict[str, Any]:
    """Verify a signed booking management token matches (bot_id, meeting_id)."""
    secret = require_function_secret()
    try:
        claims = jwt.decode(token, secret, algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired booking token") from exc
    if (
        claims.get("purpose") != "booking_manage"
        or str(claims.get("bot_id")) != str(bot_id)
        or str(claims.get("meeting_id")) != str(meeting_id)
    ):
        raise HTTPException(status_code=403, detail="Booking token does not match this meeting")
    return claims


async def _authorize_booking_mutation(
    request: Request,
    bot_id: str,
    meeting_id: str,
    booking_token: Optional[str] = None,
) -> None:
    """Require either an authenticated dashboard user with ``meetings``
    permission on ``bot_id`` OR a valid signed ``booking_token`` for
    ``(bot_id, meeting_id)``."""
    auth_header = request.headers.get("authorization")
    if auth_header and auth_header.lower().startswith("bearer "):
        claims = verify_supabase_jwt(auth_header)
        if claims.get("sub"):
            user = get_user_by_auth_id(claims["sub"], email=claims.get("email"))
            await verify_bot_permission(bot_id, user, required_tab="meetings")
            return

    token = (booking_token or request.headers.get("x-booking-token") or "").strip()
    if token:
        verify_booking_token(token, bot_id, meeting_id)
        return

    raise HTTPException(
        status_code=401,
        detail="Authentication or a valid signed booking_token is required",
    )


def _validate_checkout_redirect_url(
    url: Optional[str],
    default_url: str,
    allowed_domains: Optional[list[str]] = None,
) -> str:
    """Validate checkout success_url/cancel_url against open-redirect & scheme abuse."""
    if not url or not isinstance(url, str):
        return default_url
    cleaned = url.strip()
    if any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise HTTPException(status_code=400, detail="Invalid redirect URL")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("https", "http") or not parsed.netloc or not parsed.hostname:
        raise HTTPException(status_code=400, detail="Redirect URL must be a valid http(s) URL")
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Redirect URL must not include embedded credentials")

    host = parsed.hostname.lower().rstrip(".")
    if parsed.scheme != "https" and host not in ("localhost", "127.0.0.1"):
        raise HTTPException(status_code=400, detail="Redirect URL must use https")

    allowed_hosts: set[str] = set()
    for origin in (*ALLOWED_ORIGINS, CHATTY_FRONTEND_URL, CHATTY_BACKEND_URL):
        oh = (urlparse(origin).hostname or "").lower().rstrip(".")
        if oh:
            allowed_hosts.add(oh)
            if oh.startswith("www."):
                allowed_hosts.add(oh[4:])
    for dom in (allowed_domains or []):
        if not isinstance(dom, str) or not dom.strip():
            continue
        candidate = dom.strip()
        dh = (urlparse(candidate if "://" in candidate else f"https://{candidate}").hostname or "").lower().rstrip(".")
        if dh:
            allowed_hosts.add(dh)
            if dh.startswith("www."):
                allowed_hosts.add(dh[4:])

    stripped_host = host[4:] if host.startswith("www.") else host
    if host not in allowed_hosts and stripped_host not in allowed_hosts:
        raise HTTPException(status_code=400, detail="Redirect URL host is not permitted")
    return cleaned


async def _get_bot_or_404(bot_id: str) -> dict[str, Any]:
    res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", bot_id).execute())
    if not res.data:
        raise HTTPException(status_code=404, detail="Assistant bot not found")
    return res.data[0]


# --- 1. EVENT TYPES CRUD ---

@router.get("/api/bots/{bot_id}/event-types")
async def list_bot_event_types(
    bot_id: str,
    active_only: bool = Query(True, description="Only return active event types"),
    user: Optional[dict[str, Any]] = Depends(require_user),
):
    """List event types for an assistant bot. Non-admins always see active only."""
    await _get_bot_or_404(bot_id)
    # If authenticated owner/editor with meetings permission, allow viewing inactive too
    is_admin = False
    if user:
        try:
            await verify_bot_permission(user, bot_id, required_tab="meetings")
            is_admin = True
        except Exception:
            is_admin = False

    filter_active = True if not is_admin else active_only
    items = await event_service.list_event_types(bot_id, active_only=filter_active)
    return {"bot_id": bot_id, "event_types": items}


@router.post("/api/bots/{bot_id}/event-types")
async def create_event_type_endpoint(
    bot_id: str,
    body: EventTypeCreate,
    user: dict[str, Any] = Depends(require_user),
):
    """Create a new event type (e.g. 15m Quick Chat, 45m Product Demo). Requires editor access."""
    await verify_bot_permission(user, bot_id, required_tab="meetings")
    created = await event_service.create_event_type(bot_id, body)
    return {"status": "success", "event_type": created}


@router.get("/api/bots/{bot_id}/event-types/{event_type_id}")
async def get_event_type_endpoint(bot_id: str, event_type_id: str):
    """Fetch event type details by ID or slug."""
    await _get_bot_or_404(bot_id)
    # Try by ID first, then by slug
    item = await event_service.get_event_type(event_type_id, bot_id=bot_id)
    if not item:
        item = await event_service.get_by_slug(bot_id, event_type_id)
    if not item:
        raise HTTPException(status_code=404, detail="Event type not found")
    return {"event_type": item}


@router.patch("/api/bots/{bot_id}/event-types/{event_type_id}")
async def update_event_type_endpoint(
    bot_id: str,
    event_type_id: str,
    body: EventTypeUpdate,
    user: dict[str, Any] = Depends(require_user),
):
    """Update event type duration, buffers, notice rules, or pricing."""
    await verify_bot_permission(user, bot_id, required_tab="meetings")
    updated = await event_service.update_event_type(event_type_id, bot_id, body)
    return {"status": "success", "event_type": updated}


@router.delete("/api/bots/{bot_id}/event-types/{event_type_id}")
async def delete_event_type_endpoint(
    bot_id: str,
    event_type_id: str,
    user: dict[str, Any] = Depends(require_user),
):
    """Soft-delete an event type (deactivates without breaking past meetings)."""
    await verify_bot_permission(user, bot_id, required_tab="meetings")
    await event_service.delete_event_type(event_type_id, bot_id)
    return {"status": "success", "message": "Event type deactivated successfully"}


# --- 2. ADVANCED SLOTS CALCULATION ---

@router.get("/api/bots/{bot_id}/booking/event-slots")
async def get_event_type_slots(
    bot_id: str,
    event_type_id: Optional[str] = Query(None, description="Event type ID or slug"),
    visitor_timezone: Optional[str] = Query("America/New_York"),
    days: int = Query(14, ge=1, le=60),
):
    """Compute available booking slots with buffers, notice periods, and fatigue protection."""
    bot = await _get_bot_or_404(bot_id)
    if not bot.get("calendar_scheduling_enabled", True):
        return {"enabled": False, "message": "Calendar scheduling is disabled for this assistant"}

    # Resolve event type if passed
    event_type = None
    if event_type_id:
        event_type = await event_service.get_event_type(event_type_id, bot_id=bot_id)
        if not event_type:
            event_type = await event_service.get_by_slug(bot_id, event_type_id)

    owner_tz_str = bot.get("bot_timezone") or "America/New_York"
    now_utc = datetime.now(timezone.utc)
    horizon_utc = now_utc + timedelta(days=days + 1)

    # Fetch busy intervals & daily counts for fatigue control
    busy_intervals = await availability_service.get_busy_intervals(bot_id, now_utc, horizon_utc)
    daily_counts = await availability_service.get_daily_meeting_counts(bot_id, now_utc, horizon_utc)

    slot_result = availability_service.compute_slots(
        bot=bot,
        event_type=event_type,
        owner_tz_str=owner_tz_str,
        visitor_tz_str=visitor_timezone or "America/New_York",
        now_utc=now_utc,
        days_ahead=days,
        busy_intervals=busy_intervals,
        daily_counts=daily_counts,
    )

    slot_result["bot_id"] = bot_id
    slot_result["event_type"] = event_type
    return slot_result


# --- 3. RESERVATION CONFIRMATION, RESCHEDULE & CANCEL ---

@router.post("/api/bots/{bot_id}/booking/confirm")
async def confirm_booking_endpoint(bot_id: str, body: BookingConfirmRequest):
    """Confirm a booking reservation with race-condition conflict checking."""
    bot = await _get_bot_or_404(bot_id)
    event_type = None
    if body.event_type_id:
        event_type = await event_service.get_event_type(body.event_type_id, bot_id=bot_id)
        if not event_type:
            event_type = await event_service.get_by_slug(bot_id, body.event_type_id)

    meeting = await reservation_service.confirm_booking(body, bot, event_type=event_type)
    booking_token = mint_booking_token(
        bot_id,
        str(meeting["id"]),
        str(meeting.get("attendee_email") or body.visitor_email),
    )
    try:
        await flow_service.emit_meeting_booked(bot_id, meeting, session_id=body.session_id)
    except Exception:
        pass
    return {"status": "success", "meeting": meeting, "booking_token": booking_token}


@router.post("/api/bots/{bot_id}/booking/reschedule")
async def reschedule_booking_endpoint(
    bot_id: str,
    body: BookingRescheduleRequest,
    request: Request,
    booking_token: Optional[str] = Query(None),
):
    """Reschedule an existing appointment (requires authenticated operator or signed booking_token)."""
    await _get_bot_or_404(bot_id)
    await _authorize_booking_mutation(request, bot_id, body.meeting_id, booking_token=booking_token)
    rescheduled = await reservation_service.reschedule_booking(body, bot_id=bot_id)
    try:
        await flow_service.emit_meeting_rescheduled(bot_id, rescheduled)
    except Exception:
        pass
    return {"status": "success", "meeting": rescheduled}


@router.post("/api/bots/{bot_id}/booking/cancel")
async def cancel_booking_endpoint(
    bot_id: str,
    body: BookingCancelRequest,
    request: Request,
    booking_token: Optional[str] = Query(None),
):
    """Cancel an appointment with cancellation reason (requires authenticated operator or signed booking_token)."""
    await _get_bot_or_404(bot_id)
    await _authorize_booking_mutation(request, bot_id, body.meeting_id, booking_token=booking_token)
    cancelled = await reservation_service.cancel_booking(body, bot_id=bot_id)
    try:
        await flow_service.emit_meeting_cancelled(bot_id, cancelled)
    except Exception:
        pass
    return {"status": "success", "meeting": cancelled}


# --- 4. GDPR COMPLIANCE ENDPOINTS ---

@router.get("/api/bots/{bot_id}/booking/gdpr-export")
async def gdpr_export_endpoint(
    bot_id: str,
    email: str = Query(..., description="Attendee email address"),
    user: dict[str, Any] = Depends(require_user),
):
    """GDPR Article 15/20: Export all bookings and metadata for an attendee."""
    await verify_bot_permission(user, bot_id, required_tab="meetings")
    export_data = await gdpr_service.export_visitor_data(email=email, bot_id=bot_id)
    return export_data


@router.post("/api/bots/{bot_id}/booking/gdpr-scrub")
async def gdpr_scrub_endpoint(
    bot_id: str,
    body: GDPRScrubRequest,
    user: dict[str, Any] = Depends(require_user),
):
    """GDPR Article 17: Right to Erasure. Scrub attendee PII while preserving metrics."""
    await verify_bot_permission(user, bot_id, required_tab="meetings")
    result = await gdpr_service.scrub_visitor_pii(email=body.email, bot_id=bot_id, reason=body.reason or "GDPR Request")
    return result


# --- 5. PAID BOOKINGS CHECKOUT ---

@router.post("/api/bots/{bot_id}/booking/checkout")
async def create_booking_checkout_endpoint(
    bot_id: str,
    request: Request,
    meeting_id: str = Query(...),
    event_type_id: str = Query(...),
    success_url: Optional[str] = Query(None),
    cancel_url: Optional[str] = Query(None),
    booking_token: Optional[str] = Query(None),
):
    """Create a Stripe checkout session for a paid booking slot.

    Requires an authenticated user with ``meetings`` access or a valid signed
    ``booking_token`` for ``(bot_id, meeting_id)``, scopes the meeting lookup
    strictly to ``bot_id``, and validates redirect URLs.
    """
    bot = await _get_bot_or_404(bot_id)
    await _authorize_booking_mutation(request, bot_id, meeting_id, booking_token=booking_token)

    et = await event_service.get_event_type(event_type_id, bot_id=bot_id)
    if not et:
        et = await event_service.get_by_slug(bot_id, event_type_id)
    if not et:
        raise HTTPException(status_code=404, detail="Event type not found")

    meet_res = await run_db(
        lambda: supabase.table("chatty_meetings")
        .select("*")
        .eq("id", meeting_id)
        .eq("bot_id", bot_id)
        .limit(1)
        .execute()
    )
    if not meet_res.data:
        raise HTTPException(status_code=404, detail="Meeting not found")
    meeting = meet_res.data[0]

    backend_base = os.environ.get("CHATTY_BACKEND_URL", CHATTY_BACKEND_URL).rstrip("/")
    allowed_domains = bot.get("allowed_domains") if isinstance(bot.get("allowed_domains"), list) else []
    safe_success_url = _validate_checkout_redirect_url(
        success_url,
        f"{backend_base}/api/bots/{bot_id}/payments/return?status=success",
        allowed_domains=allowed_domains,
    )
    safe_cancel_url = _validate_checkout_redirect_url(
        cancel_url,
        f"{backend_base}/api/bots/{bot_id}/payments/return?status=cancel",
        allowed_domains=allowed_domains,
    )

    session = await payment_service.create_checkout_session(
        bot_id=bot_id,
        meeting_id=meeting_id,
        event_type=et,
        attendee_email=meeting["attendee_email"],
        success_url=safe_success_url,
        cancel_url=safe_cancel_url,
    )
    return session
