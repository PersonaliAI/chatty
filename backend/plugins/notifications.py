"""Real delivery of meeting notifications: beautiful HTML email + push.

Email channels, in priority order (EMAIL_PROVIDER_PREFERRED env var swaps which of
the first two goes first - default is "onesignal", set to "resend" to prefer that
instead; whichever isn't preferred still runs as a fallback, neither is ever removed):
  1. OneSignal Email API (if ONESIGNAL_APP_ID + ONESIGNAL_REST_API_KEY set)
  1. Resend (if RESEND_API_KEY set)
  2. Owner's connected Gmail (if the bot owner has Google linked) - html=True
  3. Logged only (no credentials / not connected) -> status "logged"

OneSignal push is sent when ONESIGNAL_* is configured and a target
external_id / subscription is available; otherwise it degrades to "logged".

Everything degrades gracefully so a booking never fails because a channel
is unconfigured - the side-effects are best-effort.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html as _html
import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx

from app.core import ssrf
from app.core.crypto import decrypt_secret
from app.core.db import run_db
from app.core.ssrf import UnsafeURLError
from app.adapters.redis_jobs import RedisJobQueue
from app.services.email_templates_common import (
    render_email_head,
    render_gdpr_footer_html,
)
from app.ports.jobs import JobQueue
from plugins import google_integrations as g

logger = logging.getLogger("kin.notifications")

WEBHOOK_JOB_QUEUE_URL = os.environ.get("CHATTY_JOB_QUEUE_URL", "").strip()
_webhook_job_queue: JobQueue | None = (
    RedisJobQueue(WEBHOOK_JOB_QUEUE_URL, stream="chatty:webhooks")
    if WEBHOOK_JOB_QUEUE_URL else None
)

ONESIGNAL_APP_ID = os.environ.get("ONESIGNAL_APP_ID", "").strip()
ONESIGNAL_REST_API_KEY = os.environ.get("ONESIGNAL_REST_API_KEY", "").strip()
ONESIGNAL_EMAIL_FROM = os.environ.get("ONESIGNAL_EMAIL_FROM", "no-reply@personaliai.com").strip()
ONESIGNAL_EMAIL_FROM_NAME = os.environ.get("ONESIGNAL_EMAIL_FROM_NAME", "Personali AI").strip()

_ONESIGNAL_URL = "https://api.onesignal.com/notifications"


def onesignal_configured() -> bool:
    return bool(ONESIGNAL_APP_ID and ONESIGNAL_REST_API_KEY)


RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
RESEND_EMAIL_FROM = os.environ.get("RESEND_EMAIL_FROM", "Chatty Team <chatty@personaliai.com>").strip()
# Which email channel to try first when both OneSignal and Resend are configured.
# Neither is ever skipped entirely - whichever isn't preferred still runs as the
# fallback before Gmail. Defaults to "onesignal" to keep existing behavior unchanged
# for anyone who hasn't set this.
EMAIL_PROVIDER_PREFERRED = os.environ.get("EMAIL_PROVIDER_PREFERRED", "onesignal").strip().lower()

_RESEND_URL = "https://api.resend.com/emails"


def resend_configured() -> bool:
    return bool(RESEND_API_KEY)


# ---------------------------------------------------------------------------
# Beautiful HTML email templates
# ---------------------------------------------------------------------------

_BRAND = "#f97316"


def _email_shell(*, title: str, intro: str, rows: list[tuple[str, str]],
                 cta_label: Optional[str] = None, cta_url: Optional[str] = None,
                 footer: str = "") -> str:
    """Fully responsive, bulletproof and GDPR-compliant notification email shell."""
    summary_box_html = ""
    if rows:
        rows_list = []
        for idx, (label, value) in enumerate(rows):
            is_last = idx == len(rows) - 1
            row_cls = "email-table-row email-table-row-last" if is_last else "email-table-row"
            border_css = "" if is_last else "border-bottom:1px solid #e2e8f0;"
            rows_list.append(
                f"""
            <tr class="{row_cls}">
              <td class="email-summary-label" style="padding:9px 12px 9px 0;{border_css}color:#64748b;
                  font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;width:38%;
                  vertical-align:top;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;">{label}</td>
              <td class="email-summary-value" align="right" style="padding:9px 0 9px 12px;{border_css}color:#0f172a;
                  font-size:14px;font-weight:600;word-break:break-word;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;">{value}</td>
            </tr>"""
            )
        rows_html = "".join(rows_list)
        summary_box_html = f"""
          <div class="email-summary-box" style="margin:18px 0;background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;padding:14px 18px;">
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
              {rows_html}
            </table>
          </div>"""

    cta_html = ""
    if cta_label and cta_url:
        cta_display = cta_label if ("→" in cta_label or "&rarr;" in cta_label) else f"{cta_label} &rarr;"
        cta_html = f"""
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:24px 0 8px;">
            <tr>
              <td align="center">
                <a href="{cta_url}" class="email-btn" style="background:{_BRAND};color:#ffffff;text-decoration:none;
                   display:inline-block;padding:14px 28px;line-height:1.4;height:auto;border-radius:10px;font-weight:700;
                   font-size:14px;text-align:center;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;">{cta_display}</a>
              </td>
            </tr>
          </table>"""

    extra_note_html = ""
    if footer:
        extra_note_html = f"""
          <p style="margin:16px 0 0;font-size:13px;line-height:1.6;color:#64748b;
             font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;">{footer}</p>"""

    head_html = render_email_head(title)
    footer_html = render_gdpr_footer_html(
        reason_text="You received this scheduling service notification because a booking was confirmed or modified with Chatty Bookings. Legal basis: GDPR Art. 6(1)(b) - Performance of a Contract.",
        preferences_url=None,
        support_email="support@personaliai.com",
        brand_color=_BRAND,
        dark_mode=False,
        is_marketing=False,
    )

    return f"""<!DOCTYPE html>
<html lang="en">
{head_html}
<body style="margin:0;padding:0;background:#f5f5f5;-webkit-font-smoothing:antialiased;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" class="email-wrapper"
         style="background:#f5f5f5;padding:32px 12px;width:100% !important;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" class="email-container email-card"
             style="max-width:560px;width:100%;background:#ffffff;border-radius:18px;overflow:hidden;
             box-shadow:0 4px 24px rgba(0,0,0,.06);">
        <tr><td class="email-pad-header" style="background:{_BRAND};padding:22px 32px;">
          <span style="color:#fff;font-size:18px;font-weight:800;letter-spacing:-.02em;
                font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;">✦ Personali AI</span>
        </td></tr>
        <tr><td class="email-pad-body" style="padding:32px 32px 24px;">
          <h1 class="email-headline" style="margin:0 0 10px;font-size:20px;line-height:28px;color:#111;font-weight:800;
              font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;">{title}</h1>
          <p style="margin:0 0 18px;font-size:14px;line-height:1.6;color:#555;word-break:break-word;
             font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;">{intro}</p>
          {summary_box_html}
          {cta_html}
          {extra_note_html}
        </td></tr>
        {footer_html}
      </table>
    </td></tr>
  </table>
</body></html>"""


def build_client_email_html(*, visitor_name: str, summary: str, start: str,
                            timezone_label: str, meeting_link: str,
                            provider: str) -> str:
    provider_label = {"google_meet": "Google Meet", "zoom": "Zoom",
                      "teams": "Microsoft Teams"}.get(provider, provider)
    # visitor_name/summary/start/timezone_label are visitor- or LLM-supplied
    # (chat booking flow) - escape before embedding in HTML sent by email.
    visitor_name_e = _html.escape(visitor_name)
    summary_e = _html.escape(summary)
    start_e = _html.escape(start)
    timezone_label_e = _html.escape(timezone_label)
    return _email_shell(
        title=f"You're booked, {visitor_name_e}! 🎉",
        intro=f"Your meeting <strong>“{summary_e}”</strong> is confirmed. "
              "We've added the details below - see you there!",
        rows=[
            ("Date &amp; Time", start_e),
            ("Timezone", timezone_label_e),
            ("Platform", provider_label),
        ],
        cta_label="Join the meeting",
        cta_url=meeting_link,
        footer="Need to reschedule? Just reply to this email.",
    )


def build_admin_email_html(*, visitor_name: str, visitor_email: str, summary: str,
                           start: str, timezone_label: str, meeting_link: str,
                           provider: str) -> str:
    provider_label = {"google_meet": "Google Meet", "zoom": "Zoom",
                      "teams": "Microsoft Teams"}.get(provider, provider)
    # Same untrusted-input note as build_client_email_html.
    visitor_name_e = _html.escape(visitor_name)
    visitor_email_e = _html.escape(visitor_email)
    summary_e = _html.escape(summary)
    start_e = _html.escape(start)
    timezone_label_e = _html.escape(timezone_label)
    return _email_shell(
        title="New meeting booked 📅",
        intro="Your AI assistant just scheduled a meeting with a new lead.",
        rows=[
            ("Lead", visitor_name_e),
            ("Email", f'<a href="mailto:{visitor_email_e}" style="color:{_BRAND};">{visitor_email_e}</a>'),
            ("Title", summary_e),
            ("Date &amp; Time", start_e),
            ("Timezone", timezone_label_e),
            ("Platform", provider_label),
        ],
        cta_label="Open meeting link",
        cta_url=meeting_link,
        footer="View full lead details in your Personali AI admin panel.",
    )


def build_team_invite_email_html(*, bot_name: str, inviter_email: str, role: str) -> str:
    # bot_name is dashboard-user-controlled (bot settings); escape before
    # embedding in HTML sent by email, same as the booking email builders.
    bot_name_e = _html.escape(bot_name)
    inviter_email_e = _html.escape(inviter_email)
    return _email_shell(
        title=f"You've been added to {bot_name_e} 👋",
        intro=f"<strong>{inviter_email_e}</strong> gave you {('admin' if role == 'admin' else 'agent')} "
              f"access to the <strong>{bot_name_e}</strong> chatbot on Chatty. "
              f"<strong>No account yet?</strong> Create one at chatty.personaliai.com using this exact "
              f"email address - this chatbot will appear in your dashboard automatically, no separate "
              f"invite link needed.",
        rows=[
            ("Chatbot", bot_name_e),
            ("Invited by", inviter_email_e),
            ("Role", role.capitalize()),
        ],
        cta_label="Sign in or create an account",
        cta_url="https://chatty.personaliai.com/login",
        footer="Use this same email address whether you're signing in or creating a new account.",
    )


def build_booking_otp_email_html(*, bot_name: str, code: str) -> str:
    bot_name_e = _html.escape(bot_name or "Chatty Assistant")
    code_e = _html.escape(code)
    return _email_shell(
        title="Verify your email to confirm booking 🔒",
        intro=f"We received a meeting reservation request with <strong>{bot_name_e}</strong>. "
              f"Please enter the verification code below in your chat to confirm your appointment. "
              f"This code will expire in 10 minutes.",
        rows=[
            ("Assistant", bot_name_e),
            ("Verification Code", f"<span style='font-size:22px;font-weight:700;letter-spacing:4px;color:#c2410c;font-family:Consolas,monospace;'>{code_e}</span>"),
            ("Expires In", "10 minutes"),
        ],
        footer="If you did not request this appointment, you can safely ignore this email.",
    )


def build_cancel_email_html(*, visitor_name: str, summary: str, start: str, timezone_label: str) -> str:
    visitor_name_e = _html.escape(visitor_name or "there")
    summary_e = _html.escape(summary or "your meeting")
    start_e = _html.escape(start or "")
    tz_e = _html.escape(timezone_label or "UTC")
    return _email_shell(
        title="Meeting cancelled",
        intro=f"Hi {visitor_name_e}, your meeting <strong>{summary_e}</strong> scheduled for <strong>{start_e} ({tz_e})</strong> has been cancelled.",
        rows=[
            ("Meeting", summary_e),
            ("Original Time", f"{start_e} ({tz_e})"),
            ("Status", "Cancelled"),
        ],
        footer="If this was unexpected or you'd like to rebook, just start a new chat with us or reply to this email.",
    )


def build_meeting_reply_email_html(*, title: str, reply_text: str) -> str:
    title_e = _html.escape(title or "Meeting Update")
    reply_html = _html.escape(reply_text or "").replace("\n", "<br/>")
    return _email_shell(
        title=title_e,
        intro=reply_html,
        rows=[],
        footer="Need further changes? Simply reply directly to this email.",
    )


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


async def _send_onesignal_email(*, to: str, subject: str, html: str, reply_to: Optional[str] = None) -> bool:
    if not onesignal_configured():
        return False
    payload = {
        "app_id": ONESIGNAL_APP_ID,
        "email_subject": subject,
        "email_body": html,
        "email_from_name": ONESIGNAL_EMAIL_FROM_NAME,
        "email_from_address": ONESIGNAL_EMAIL_FROM,
        "include_email_tokens": [to],
        "target_channel": "email",
    }
    if reply_to:
        payload["email_reply_to_address"] = reply_to
    headers = {
        "Authorization": f"Key {ONESIGNAL_REST_API_KEY}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(_ONESIGNAL_URL, json=payload, headers=headers)
        if r.status_code < 300:
            return True
        logger.warning("OneSignal email failed (%s): %s", r.status_code, r.text[:300])
        return False
    except Exception:
        logger.exception("OneSignal email request errored")
        return False


async def _send_resend_email(*, to: str, subject: str, html: str, reply_to: Optional[str] = None) -> bool:
    if not resend_configured():
        return False
    payload = {
        "from": RESEND_EMAIL_FROM,
        "to": [to],
        "subject": subject,
        "html": html,
    }
    if reply_to:
        payload["reply_to"] = reply_to
    headers = {
        "Authorization": f"Bearer {RESEND_API_KEY}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(_RESEND_URL, json=payload, headers=headers)
        if r.status_code < 300:
            return True
        logger.warning("Resend email failed (%s): %s", r.status_code, r.text[:300])
        return False
    except Exception:
        logger.exception("Resend email request errored")
        return False


# Ordered (label, sender) pairs - EMAIL_PROVIDER_PREFERRED controls which goes first,
# but both always run; the non-preferred one is the fallback, never removed.
def _email_channels() -> list[tuple[str, Any]]:
    channels = [("sent", _send_onesignal_email), ("sent_resend", _send_resend_email)]
    if EMAIL_PROVIDER_PREFERRED == "resend":
        channels.reverse()
    return channels


ADMIN_ALERT_EMAIL = os.environ.get("ADMIN_ALERT_EMAIL", "").strip()


async def send_admin_alert_email(*, subject: str, html: str) -> bool:
    """System-level alert, not tied to any particular Kin user - for things
    like critical system failures, where there's no per-user context to hang
    the notification off of. Tries every configured email channel (OneSignal,
    Resend) before falling back to a log line (visible in Cloud Logging), so
    the alert is never just silently dropped."""
    if not ADMIN_ALERT_EMAIL:
        logger.warning("ADMIN_ALERT_EMAIL not set; alert not sent: %s", subject)
        return False
    for _, sender in _email_channels():
        if await sender(to=ADMIN_ALERT_EMAIL, subject=subject, html=html):
            return True
    logger.warning("admin alert email failed to send: %s", subject)
    return False


async def _send_gmail_html(*, supabase, owner_user: dict, to: str,
                           subject: str, html: str) -> bool:
    try:
        await g.send_gmail(supabase, owner_user, to=[to], subject=subject,
                           body=html, html=True)
        return True
    except Exception:
        logger.exception("Gmail fallback send failed")
        return False


async def deliver_email(*, supabase, owner_user: dict, to: str, subject: str,
                        html: str, reply_to: Optional[str] = None) -> str:
    """Best-effort email delivery. Tries OneSignal and Resend in whichever order
    EMAIL_PROVIDER_PREFERRED specifies (both run regardless - the non-preferred
    one is the fallback), then the owner's connected Gmail, before giving up.
    Returns the resulting status string: 'sent' (OneSignal), 'sent_resend',
    'sent_gmail', or 'logged'.

    `reply_to` (used by meeting notifications to route a visitor's reply
    into that meeting's thread - see plugins/agent_tools.py's
    _meeting_reply_to) is honored by both OneSignal and Resend regardless of
    which one actually ends up sending, since either could be the preferred
    channel; the Gmail fallback doesn't support it (rare path, Gmail's own
    reply-to would need a header this SDK call doesn't expose)."""
    for status, sender in _email_channels():
        if await sender(to=to, subject=subject, html=html, reply_to=reply_to):
            return status
    # Fall back to owner's Gmail if they have Google connected
    if owner_user and owner_user.get("google_access_token"):
        if await _send_gmail_html(supabase=supabase, owner_user=owner_user, to=to,
                                  subject=subject, html=html):
            return "sent_gmail"
    return "logged"


async def send_booking_otp_email(*, to: str, code: str, bot_name: str, supabase=None, owner_user: Optional[dict] = None) -> bool:
    """Send a 6-digit OTP verification email to the prospective meeting attendee."""
    subject = f"Your verification code is {code}"
    html = build_booking_otp_email_html(bot_name=bot_name, code=code)
    if supabase and owner_user:
        status = await deliver_email(supabase=supabase, owner_user=owner_user, to=to, subject=subject, html=html)
        return status in ("sent", "sent_resend", "sent_gmail")
    for _, sender in _email_channels():
        try:
            if await sender(to=to, subject=subject, html=html):
                return True
        except Exception:
            logger.exception("Failed to send booking OTP via email channel")
    return False


async def get_push_subscription_ids(*, supabase, bot_id: str,
                                    external_ids: list[str]) -> list[str]:
    ids = [str(value).strip() for value in external_ids if str(value).strip()]
    if not ids or not bot_id:
        return []
    try:
        result = await run_db(lambda: supabase.table("chatty_push_subscriptions")
            .select("subscription_id").eq("bot_id", bot_id).in_("external_id", ids)
            .not_.is_("subscription_id", "null").order("last_seen_at", desc=True)
            .limit(20).execute())
        return list(dict.fromkeys(str(row.get("subscription_id")) for row in (result.data or []) if row.get("subscription_id")))
    except Exception:
        logger.warning("push subscription lookup unavailable", exc_info=True)
        return []


async def deliver_push(*, headings: str, contents: str,
                       external_id: Optional[str] = None,
                       subscription_ids: Optional[list[str]] = None) -> str:
    """Best-effort OneSignal push. Returns 'delivered' or 'logged'.
    Without a target subscription/external_id we can't push, so we log."""
    if not onesignal_configured() or (not external_id and not subscription_ids):
        return "logged"
    payload = {
        "app_id": ONESIGNAL_APP_ID,
        "headings": {"en": headings},
        "contents": {"en": contents},
        "target_channel": "push",
    }
    if subscription_ids:
        payload["include_subscription_ids"] = list(dict.fromkeys(subscription_ids))[:200]
    else:
        payload["include_aliases"] = {"external_id": [external_id]}
    headers = {
        "Authorization": f"Key {ONESIGNAL_REST_API_KEY}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(_ONESIGNAL_URL, json=payload, headers=headers)
        if r.status_code >= 300:
            logger.warning("OneSignal push failed (%s): %s", r.status_code, r.text[:300])
            return "logged"
        try:
            recipients = r.json().get("recipients")
        except Exception:
            recipients = None
        if recipients == 0:
            logger.info("OneSignal accepted push but found no subscribed recipients")
            return "logged"
        return "delivered"
    except Exception:
        logger.exception("OneSignal push request errored")
        return "logged"


async def deliver_webhook(*, url: str, event: str, bot_id: str, data: dict) -> bool:
    """Best-effort POST of `{event, bot_id, data, timestamp}` to a customer-configured
    webhook URL (e.g. Zapier, Slack incoming webhook, or their own backend). Fire-and-
    forget - failures are logged, never raised, so a broken customer endpoint can't
    break the conversation/lead flow that triggered it."""
    if not url:
        return False
    payload = {
        "event": event,
        "bot_id": bot_id,
        "data": data,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    # Re-checked here, not just at registration (this field has no registration
    # endpoint of its own in this codebase, but even where a URL IS validated at
    # registration, deliveries can happen well after - DNS could point somewhere
    # else by then). ssrf.request_async resolves and validates the host once
    # and connects to that exact IP, so there's no second, attacker-controlled
    # DNS lookup between the check and the connection (DNS rebinding).
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await ssrf.request_async(client, "POST", url, json=payload)
        return r.status_code < 300
    except UnsafeURLError:
        logger.warning("Webhook delivery blocked for %s (event=%s): unsafe URL", url, event)
        return False
    except Exception:
        logger.exception("Webhook delivery failed for %s (event=%s)", url, event)
        return False


# ---------------------------------------------------------------------------
# Subscription-based webhooks (chatty_webhooks / chatty_webhook_deliveries)
#
# Separate from deliver_webhook() above, which remains the delivery path for
# the legacy single chatty_bots.webhook_url field (unsigned, "new_conversation"
# only) so existing customers using that field keep working unchanged. This
# is the newer multi-subscription system: a bot can register several
# webhooks, each filtered to specific event types, each with its own HMAC
# signing secret and a durable retry queue.
# ---------------------------------------------------------------------------

WEBHOOK_EVENTS = (
    # Session lifecycle
    "session.started",
    "session.ended",
    "session.assigned",
    "session.resolved",
    "session.transferred",
    # Messages
    "message.user",
    "message.assistant",
    "message.agent",
    # Leads
    "lead.created",
    "lead.updated",
    "lead.exported",
    # Meetings / calendar
    "meeting.booked",
    "meeting.cancelled",
    "meeting.rescheduled",
    # SLA
    "sla.first_response_breached",
    "sla.resolution_breached",
    # CSAT
    "csat.submitted",
    # Knowledge base
    "knowledge.source_added",
    "knowledge.source_deleted",
)

# Seconds to wait before each retry: 1s, 5s, 30s, 5min, 30min, 2h, 8h.
# 7 attempts total (the initial send + 6 of these) before an event is dropped.
WEBHOOK_BACKOFF_SCHEDULE = [1, 5, 30, 300, 1800, 7200, 28800]
WEBHOOK_MAX_ATTEMPTS = len(WEBHOOK_BACKOFF_SCHEDULE) + 1
WEBHOOK_TIMEOUT_SECONDS = 10
WEBHOOK_PROCESSING_LEASE_SECONDS = 10 * 60


def sign_webhook_body(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def sign_standard_webhook(secret: str, webhook_id: str, timestamp: int, body: bytes) -> str:
    """Compute a Standard Webhooks `v1,<base64>` HMAC-SHA256 signature over
    `<webhook-id>.<webhook-timestamp>.<body>`."""
    clean_secret = (secret or "").strip()
    if clean_secret.startswith("whsec_"):
        raw_part = clean_secret[6:]
        try:
            key_bytes = base64.b64decode(raw_part, validate=True)
        except Exception:
            key_bytes = raw_part.encode("utf-8")
    else:
        key_bytes = clean_secret.encode("utf-8")
    signed_content = f"{webhook_id}.{timestamp}.".encode("utf-8") + body
    sig_b64 = base64.b64encode(hmac.new(key_bytes, signed_content, hashlib.sha256).digest()).decode("utf-8")
    return f"v1,{sig_b64}"


async def _post_signed_webhook(
    url: str,
    secret: str,
    payload: dict,
    *,
    delivery_id: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """Returns (success, error_message). Emits Standard Webhooks headers
    (`webhook-id`, `webhook-timestamp`, `webhook-signature`) alongside legacy `X-Chatty-Signature`."""
    from app.services.slack_escalation import _is_slack_webhook_url, format_slack_webhook_payload

    effective_payload = format_slack_webhook_payload(payload) if _is_slack_webhook_url(url) else payload
    body = json.dumps(effective_payload, default=str).encode()
    raw_secret = decrypt_secret(secret) if secret else ""
    legacy_signature = sign_webhook_body(raw_secret, body)
    msg_id = delivery_id or f"msg_{uuid.uuid4().hex}"
    ts = int(time.time())
    std_signature = sign_standard_webhook(raw_secret, msg_id, ts, body)
    headers = {
        "Content-Type": "application/json",
        "X-Chatty-Signature": legacy_signature,
        "webhook-id": msg_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": std_signature,
    }
    # Re-checked here, not just at registration - retries can happen up to
    # WEBHOOK_BACKOFF_SCHEDULE's full 8h window after the URL was validated,
    # long enough for DNS to point somewhere else by delivery time.
    # ssrf.request_async pins the connection to the IP it just validated, so
    # a rebound DNS record between check and connect can't redirect delivery
    # to a private address.
    try:
        async with httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_SECONDS) as client:
            r = await ssrf.request_async(
                client, "POST", url,
                content=body,
                headers=headers,
            )
        if r.status_code < 300:
            return True, None
        return False, f"HTTP {r.status_code}"
    except UnsafeURLError as exc:
        return False, f"unsafe URL: {exc}"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:300]


async def enqueue_webhook_event(
    supabase, *, bot_id: str, event: str, session_id: str = "", data: dict,
    job_queue: JobQueue | None = None,
) -> None:
    """Fan out `event` to every active chatty_webhooks subscription for this
    bot that's subscribed to it. First attempt happens inline; on failure the
    delivery is queued for retry (see process_due_webhook_retries). Never
    raises - a broken/slow customer endpoint must never affect the chat flow
    that triggered the event."""
    try:
        from app.services.flow_runtime import enqueue_flow_event
        await enqueue_flow_event(
            supabase, bot_id=bot_id, event=event, session_id=session_id,
            data=data, job_queue=job_queue or _webhook_job_queue,
        )
    except Exception:
        logger.exception("Flow event handoff failed")
    try:
        res = await run_db(lambda: (
            supabase.table("chatty_webhooks")
            .select("id, url, secret, events")
            .eq("bot_id", bot_id)
            .eq("active", True)
            .execute()
        ))
        webhooks = res.data or []
    except Exception:
        logger.exception("Webhook subscription lookup failed")
        return

    subscribed = [w for w in webhooks if event in (w.get("events") or [])]
    if not subscribed:
        return

    payload = {
        "event": event,
        "bot_id": bot_id,
        "session_id": session_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data": data,
    }

    queue = job_queue or _webhook_job_queue
    for wh in subscribed:
        delivery_id = f"msg_{uuid.uuid4().hex}"
        if queue:
            delivery_row_id = None
            try:
                ins_res = await run_db(lambda wh_id=wh["id"]: supabase.table("chatty_webhook_deliveries").insert({
                    "webhook_id": wh_id,
                    "event": event,
                    "payload": payload,
                    "status": "queued",
                    "attempt_count": 0,
                }).execute())
                if getattr(ins_res, "data", None):
                    delivery_row_id = ins_res.data[0].get("id")
            except Exception:
                logger.debug("Non-fatal: could not pre-log queued webhook delivery", exc_info=True)
            try:
                # Security: NEVER serialize plaintext webhook signing secret into Redis Streams.
                # Pass only webhook_id + delivery metadata; worker looks up and decrypts secret from DB.
                await queue.enqueue(
                    name="webhook.deliver",
                    payload={
                        "webhook_id": wh["id"],
                        "delivery_id": delivery_id,
                        "delivery_row_id": delivery_row_id,
                        "url": wh["url"],
                        "payload": payload,
                    },
                    idempotency_key=f"{wh['id']}:{payload['timestamp']}:{event}",
                )
                continue
            except Exception:
                logger.exception("webhook queue publish failed; falling back to inline delivery")
        ok, err = await _post_signed_webhook(wh["url"], wh["secret"], payload, delivery_id=delivery_id)
        if ok:
            try:
                await run_db(lambda wh_id=wh["id"]: supabase.table("chatty_webhook_deliveries").insert({
                    "webhook_id": wh_id,
                    "event": event,
                    "payload": payload,
                    "status": "delivered",
                    "attempt_count": 1,
                    "delivered_at": datetime.now(timezone.utc).isoformat(),
                }).execute())
            except Exception:
                pass
            continue
        try:
            await run_db(lambda wh_id=wh["id"], err_msg=err: supabase.table("chatty_webhook_deliveries").insert({
                "webhook_id": wh_id,
                "event": event,
                "payload": payload,
                "status": "pending",
                "attempt_count": 1,
                "next_attempt_at": (
                    datetime.now(timezone.utc) + timedelta(seconds=WEBHOOK_BACKOFF_SCHEDULE[0])
                ).isoformat(),
                "last_error": err_msg,
            }).execute())
        except Exception:
            logger.exception("failed to enqueue webhook retry for %s", wh.get("url"))


async def _record_worker_delivery_outcome(
    sb: Any,
    *,
    webhook_id: Optional[str],
    delivery_row_id: Optional[str],
    payload: dict,
    ok: bool,
    err: Optional[str],
) -> None:
    if sb is None or not webhook_id:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        if delivery_row_id:
            upd: dict[str, Any] = {
                "status": "delivered" if ok else "failed",
                "attempt_count": 1,
                "last_error": None if ok else err,
            }
            if ok:
                upd["delivered_at"] = now_iso
            await run_db(
                lambda: sb.table("chatty_webhook_deliveries")
                .update(upd)
                .eq("id", delivery_row_id)
                .execute()
            )
        else:
            row: dict[str, Any] = {
                "webhook_id": webhook_id,
                "event": str(payload.get("event") or "unknown"),
                "payload": payload,
                "status": "delivered" if ok else "failed",
                "attempt_count": 1,
                "last_error": None if ok else err,
            }
            if ok:
                row["delivered_at"] = now_iso
            await run_db(lambda: sb.table("chatty_webhook_deliveries").insert(row).execute())
    except Exception:
        logger.debug("Non-fatal: failed to record worker webhook delivery outcome", exc_info=True)


async def process_webhook_job(job: dict, *, supabase_client: Any = None) -> tuple[bool, Optional[str]]:
    """Worker entry point for one queued webhook delivery.

    Looks up and decrypts the webhook signing secret by `webhook_id` from
    `chatty_webhooks` (never relying on plaintext secrets in Redis Streams),
    delivers with Standard Webhooks headers, and records the outcome in
    `chatty_webhook_deliveries`.
    """
    payload = job.get("payload")
    if not isinstance(payload, dict) or not payload:
        return False, "invalid webhook job payload"

    webhook_id = job.get("webhook_id")
    delivery_id = job.get("delivery_id")
    delivery_row_id = job.get("delivery_row_id")

    sb = supabase_client
    if webhook_id:
        if sb is None:
            from app.core.clients import supabase as _default_supabase
            sb = _default_supabase
        try:
            wh_res = await run_db(
                lambda: sb.table("chatty_webhooks")
                .select("id, url, secret, active")
                .eq("id", webhook_id)
                .limit(1)
                .execute()
            )
            wh = wh_res.data[0] if (wh_res and wh_res.data) else None
        except Exception as exc:
            logger.warning("Failed to look up webhook %s in worker: %s", webhook_id, exc)
            return False, f"webhook lookup failed: {exc}"
        if not wh or not wh.get("active"):
            await _record_worker_delivery_outcome(
                sb,
                webhook_id=webhook_id,
                delivery_row_id=delivery_row_id,
                payload=payload,
                ok=False,
                err="webhook removed or deactivated",
            )
            return False, "webhook removed or deactivated"
        url = wh["url"]
        secret = decrypt_secret(wh.get("secret") or "")
        ok, err = await _post_signed_webhook(url, secret, payload, delivery_id=delivery_id)
        await _record_worker_delivery_outcome(
            sb,
            webhook_id=webhook_id,
            delivery_row_id=delivery_row_id,
            payload=payload,
            ok=ok,
            err=err,
        )
        return ok, err

    # Legacy rolling-deploy fallback for in-flight jobs without webhook_id
    if not job.get("url") or not job.get("secret"):
        return False, "invalid webhook job payload"
    return await _post_signed_webhook(
        job["url"],
        decrypt_secret(str(job["secret"])),
        payload,
        delivery_id=delivery_id,
    )


async def process_due_webhook_retries(supabase, *, limit: int = 100) -> dict:
    """Cron entry point: attempt every delivery whose next_attempt_at has
    passed. Reschedules on failure per WEBHOOK_BACKOFF_SCHEDULE, or marks
    'failed' (dropped) once WEBHOOK_MAX_ATTEMPTS is reached."""
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        res = await run_db(lambda: (
            supabase.table("chatty_webhook_deliveries")
            .select("*")
            .eq("status", "pending")
            .lte("next_attempt_at", now_iso)
            .order("next_attempt_at")
            .limit(limit)
            .execute()
        ))
        stale_cutoff = (datetime.now(timezone.utc) - timedelta(seconds=WEBHOOK_PROCESSING_LEASE_SECONDS)).isoformat()
        stale_res = await run_db(lambda: (
            supabase.table("chatty_webhook_deliveries")
            .select("*")
            .eq("status", "processing")
            .lt("processing_started_at", stale_cutoff)
            .order("processing_started_at")
            .limit(limit)
            .execute()
        ))
        due = (res.data or []) + (stale_res.data or [])
    except Exception:
        logger.exception("webhook retry lookup failed")
        return {"processed": 0, "delivered": 0, "dropped": 0}

    delivered = 0
    dropped = 0
    for delivery in due:
        expected_status = delivery.get("status") or "pending"
        processing_token = uuid.uuid4().hex
        claim_query = supabase.table("chatty_webhook_deliveries").update({
            "status": "processing",
            "processing_started_at": datetime.now(timezone.utc).isoformat(),
            "processing_token": processing_token,
        }).eq("id", delivery["id"]).eq("status", expected_status)
        if expected_status == "processing":
            claim_query = claim_query.eq("processing_started_at", delivery.get("processing_started_at"))
        try:
            claim_res = await run_db(lambda: claim_query.select("id").execute())
        except Exception:
            logger.exception("webhook delivery claim failed for %s", delivery.get("id"))
            continue
        if not claim_res or not claim_res.data:
            # Another cron instance owns this row, or it was completed between
            # the scan and claim. Never deliver without an exclusive claim.
            continue

        try:
            wh_res = await run_db(lambda: (
                supabase.table("chatty_webhooks")
                .select("id, url, secret, active")
                .eq("id", delivery["webhook_id"])
                .limit(1)
                .execute()
            ))
            wh = wh_res.data[0] if wh_res.data else None
        except Exception:
            wh = None

        if not wh or not wh.get("active"):
            await run_db(lambda: supabase.table("chatty_webhook_deliveries").update(
                {"status": "failed", "last_error": "webhook removed or deactivated",
                 "processing_started_at": None, "processing_token": None}
            ).eq("id", delivery["id"]).eq("status", "processing").eq("processing_token", processing_token).execute())
            dropped += 1
            continue

        ok, err = await _post_signed_webhook(wh["url"], wh["secret"], delivery["payload"])
        attempt = int(delivery.get("attempt_count") or 0) + 1

        if ok:
            await run_db(lambda: supabase.table("chatty_webhook_deliveries").update({
                "status": "delivered",
                "attempt_count": attempt,
                "delivered_at": datetime.now(timezone.utc).isoformat(),
                "processing_started_at": None, "processing_token": None,
            }).eq("id", delivery["id"]).eq("status", "processing").eq("processing_token", processing_token).execute())
            delivered += 1
            continue

        if attempt >= WEBHOOK_MAX_ATTEMPTS:
            await run_db(lambda: supabase.table("chatty_webhook_deliveries").update({
                "status": "failed", "attempt_count": attempt, "last_error": err,
                "processing_started_at": None, "processing_token": None,
            }).eq("id", delivery["id"]).eq("status", "processing").eq("processing_token", processing_token).execute())
            dropped += 1
        else:
            backoff = WEBHOOK_BACKOFF_SCHEDULE[min(attempt - 1, len(WEBHOOK_BACKOFF_SCHEDULE) - 1)]
            await run_db(lambda: supabase.table("chatty_webhook_deliveries").update({
                "attempt_count": attempt,
                "last_error": err,
                "next_attempt_at": (datetime.now(timezone.utc) + timedelta(seconds=backoff)).isoformat(),
                "status": "pending", "processing_started_at": None, "processing_token": None,
            }).eq("id", delivery["id"]).eq("status", "processing").eq("processing_token", processing_token).execute())

    return {"processed": len(due), "delivered": delivered, "dropped": dropped}


async def detect_and_fire_ended_sessions(supabase, *, idle_minutes: int = 30, limit: int = 200) -> dict:
    """Cron entry point: chatty_sessions have no explicit 'the visitor left'
    signal, so this scans for sessions that have gone idle_minutes without a
    new message and haven't already fired session.ended, then fires it once
    per session."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=idle_minutes)).isoformat()
    try:
        res = await run_db(lambda: (
            supabase.table("chatty_sessions")
            .select("id, bot_id, session_id, last_message_at")
            .eq("ended_webhook_fired", False)
            .lt("last_message_at", cutoff)
            .limit(limit)
            .execute()
        ))
        sessions = res.data or []
    except Exception:
        logger.exception("idle-session scan failed")
        return {"fired": 0}

    fired = 0
    for s in sessions:
        await enqueue_webhook_event(
            supabase,
            bot_id=s["bot_id"],
            event="session.ended",
            session_id=s["session_id"],
            data={"idle_minutes": idle_minutes, "last_message_at": s.get("last_message_at")},
        )
        try:
            await run_db(lambda: supabase.table("chatty_sessions").update(
                {"ended_webhook_fired": True}
            ).eq("id", s["id"]).execute())
        except Exception:
            logger.exception("failed to mark session %s as ended-fired", s["id"])
        fired += 1

    return {"fired": fired}
