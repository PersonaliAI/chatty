"""Tools the AI assistant can call from the Chatty widget.

Deliberately small: the widget only ever offers a hard-restricted allowlist
of tool names (see main.py's `allowed_tool_names` construction), so this
file only implements those - calendar booking (Google + Outlook), lead
capture, and web search. It used to be a full copy of Kin's much larger
tool-calling module (Gmail, Tasks, Contacts, MCP, memory, scheduling,
social posting, etc.); all of that was dead code here since the widget can
never select those tools, and has been removed.
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import os
import urllib.parse
from datetime import datetime, timedelta, timezone
import re
import secrets
import time
from typing import Any, Optional

import httpx
import pytz

from plugins import google_integrations as g
from plugins import microsoft_integrations as ms
from plugins import notifications as notify

from app.core.config import GEMINI_FALLBACK_MODELS, MODEL_NAME, RESEND_INBOUND_DOMAIN
from app.core.db import run_db
from app.services import booking_service
from app.adapters.supabase_audit import SupabaseAuditLogRepository

logger = logging.getLogger("chatty.tools")

# ---------------------------------------------------------------------------
# Anti-fake-meeting defenses: Domain blocklists & OTP cache
# ---------------------------------------------------------------------------

DISPOSABLE_EMAIL_DOMAINS: frozenset[str] = frozenset({
    "mailinator.com", "guerrillamail.com", "guerrillamail.net", "guerrillamail.biz", "guerrillamail.org",
    "sharklasers.com", "grr.la", "guerrillamailblock.com", "10minutemail.com", "10minutemail.net",
    "tempmail.com", "temp-mail.org", "tempmail.net", "throwawaymail.com", "yopmail.com", "yopmail.net",
    "yopmail.fr", "cool.fr.nf", "jetable.fr.nf", "dispostable.com", "trashmail.com", "trashmail.net",
    "trashmail.me", "getairmail.com", "fakemailgenerator.com", "mohmal.com", "inboxkitten.com",
    "mytemp.email", "generator.email", "tempail.com", "burnermail.io", "nada.ltd", "dropmail.me",
    "crazymailing.com", "armyspy.com", "cuvox.de", "dayrep.com", "fleckens.hu", "gustr.com",
    "jourrapide.com", "rhyta.com", "superrito.com", "teleworm.us", "einrot.com", "trash-mail.com",
    "fakeinbox.com", "emailondeck.com", "mintemail.com", "spam4.me", "bccto.me", "chacuo.net",
    "0815.ru", "0-mail.com", "0wnd.net", "0wnd.org", "10mail.org", "20minutemail.com", "33mail.com",
    "anonaddy.me", "bouncr.com", "discard.email", "disposablemail.com", "dodgeit.com", "drdrb.net",
    "e4ward.com", "filzmail.com", "getnada.com", "gishpuppy.com", "harakirimail.com", "incognitomail.org",
    "jetable.org", "kasmail.com", "maildrop.cc", "mailcatch.com", "mailnesia.com", "mailnull.com",
    "mytempemail.com", "noclickemail.com", "notmailinator.com", "nowmymail.com", "oneoffmail.com",
    "pookmail.com", "safetymail.info", "soodonims.com", "spambox.us", "spamfree24.org",
    "spamgourmet.com", "tempemail.net", "tempr.email", "trashymail.com", "wegwerfemail.de", "whyspam.me",
})

CONSUMER_EMAIL_DOMAINS: frozenset[str] = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.fr", "yahoo.es", "yahoo.de",
    "yahoo.co.in", "yahoo.ca", "yahoo.com.au", "ymail.com", "rocketmail.com",
    "hotmail.com", "hotmail.co.uk", "hotmail.fr", "hotmail.es", "hotmail.de",
    "outlook.com", "outlook.co.uk", "outlook.fr", "live.com", "live.co.uk", "msn.com",
    "icloud.com", "me.com", "mac.com",
    "aol.com", "aim.com",
    "proton.me", "protonmail.com", "protonmail.ch",
    "zoho.com", "zohomail.com",
    "mail.com", "email.com",
    "gmx.com", "gmx.net", "gmx.de",
    "yandex.com", "yandex.ru", "ya.ru",
    "fastmail.com", "fastmail.fm",
    "tutanota.com", "tutamail.com", "tuta.io",
    "comcast.net", "sbcglobal.net", "att.net", "verizon.net",
    "charter.net", "cox.net", "bellsouth.net",
})

_IN_MEMORY_OTP: dict[str, dict[str, Any]] = {}
_MAX_IN_MEMORY_OTP = 5000
_OTP_MAX_ATTEMPTS = 5


def _prune_in_memory_otp(now: Optional[float] = None) -> None:
    """Evict expired OTP entries and strictly bound _IN_MEMORY_OTP size."""
    ts = now if now is not None else time.time()
    expired = [k for k, v in _IN_MEMORY_OTP.items() if float(v.get("expires_at", 0)) <= ts]
    for k in expired:
        _IN_MEMORY_OTP.pop(k, None)
    if len(_IN_MEMORY_OTP) >= _MAX_IN_MEMORY_OTP:
        oldest = sorted(_IN_MEMORY_OTP.items(), key=lambda kv: float(kv[1].get("expires_at", 0)))
        for k, _ in oldest[: len(_IN_MEMORY_OTP) - _MAX_IN_MEMORY_OTP + 1]:
            _IN_MEMORY_OTP.pop(k, None)


def _otp_cache_key(bot_id: str, session_id: str, email: str) -> str:
    clean_email = email.strip().lower()
    return f"chatty:otp:{bot_id}:{session_id}:{clean_email}"


async def _delete_booking_otp(bot_id: str, session_id: str, email: str) -> None:
    """Purge OTP state from both in-memory store and Upstash Redis."""
    key = _otp_cache_key(bot_id, session_id, email)
    _IN_MEMORY_OTP.pop(key, None)
    try:
        from app.core.security import UPSTASH_REDIS_REST_URL, UPSTASH_REDIS_REST_TOKEN, _get_upstash_client
        if UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN:
            client = _get_upstash_client()
            await client.post(
                UPSTASH_REDIS_REST_URL,
                headers={"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"},
                json=["DEL", key],
            )
    except Exception:
        logger.warning("Failed to delete OTP from Upstash", exc_info=True)


async def _save_booking_otp(bot_id: str, session_id: str, email: str, code: str, ttl_seconds: int = 600) -> None:
    key = _otp_cache_key(bot_id, session_id, email)
    now = time.time()
    _prune_in_memory_otp(now)
    payload = {"code": code, "verified": False, "attempts": 0, "expires_at": now + ttl_seconds}
    _IN_MEMORY_OTP[key] = payload

    try:
        from app.core.security import UPSTASH_REDIS_REST_URL, UPSTASH_REDIS_REST_TOKEN, _get_upstash_client
        if UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN:
            client = _get_upstash_client()
            await client.post(
                UPSTASH_REDIS_REST_URL,
                headers={"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"},
                json=["SET", key, json.dumps(payload), "EX", ttl_seconds],
            )
    except Exception:
        logger.warning("Failed to store OTP in Upstash, retained in-memory", exc_info=True)


async def _get_booking_otp_state(bot_id: str, session_id: str, email: str) -> Optional[dict[str, Any]]:
    key = _otp_cache_key(bot_id, session_id, email)
    now = time.time()

    try:
        from app.core.security import UPSTASH_REDIS_REST_URL, UPSTASH_REDIS_REST_TOKEN, _get_upstash_client
        if UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN:
            client = _get_upstash_client()
            resp = await client.post(
                UPSTASH_REDIS_REST_URL,
                headers={"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"},
                json=["GET", key],
            )
            if resp.status_code < 300:
                raw = resp.json().get("result")
                if raw:
                    return json.loads(raw)
    except Exception:
        logger.warning("Failed to fetch OTP from Upstash, checking in-memory", exc_info=True)

    state = _IN_MEMORY_OTP.get(key)
    if state and state.get("expires_at", 0) > now:
        return state
    return None


async def _mark_booking_otp_verified(bot_id: str, session_id: str, email: str) -> None:
    key = _otp_cache_key(bot_id, session_id, email)
    state = await _get_booking_otp_state(bot_id, session_id, email) or {}
    state["verified"] = True
    _IN_MEMORY_OTP[key] = state

    try:
        from app.core.security import UPSTASH_REDIS_REST_URL, UPSTASH_REDIS_REST_TOKEN, _get_upstash_client
        if UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN:
            client = _get_upstash_client()
            await client.post(
                UPSTASH_REDIS_REST_URL,
                headers={"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"},
                json=["SET", key, json.dumps(state), "EX", 600],
            )
    except Exception:
        pass


async def _increment_booking_otp_attempts(bot_id: str, session_id: str, email: str) -> int:
    key = _otp_cache_key(bot_id, session_id, email)
    state = await _get_booking_otp_state(bot_id, session_id, email)
    if not state:
        return 0
    state["attempts"] = state.get("attempts", 0) + 1
    _IN_MEMORY_OTP[key] = state

    try:
        from app.core.security import UPSTASH_REDIS_REST_URL, UPSTASH_REDIS_REST_TOKEN, _get_upstash_client
        if UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN:
            client = _get_upstash_client()
            await client.post(
                UPSTASH_REDIS_REST_URL,
                headers={"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"},
                json=["SET", key, json.dumps(state), "EX", 600],
            )
    except Exception:
        pass
    return state["attempts"]


def _meeting_reply_to(meeting_id: str) -> Optional[str]:
    """A unique Reply-To address for a meeting's confirmation/reschedule
    emails, so a visitor's reply lands on the right chatty_meetings row
    instead of nowhere - see app/routers/webhooks.py::resend_inbound. None
    (no Reply-To header) when RESEND_INBOUND_DOMAIN isn't configured, which
    just means replies aren't captured, not that sending fails."""
    if not RESEND_INBOUND_DOMAIN or not meeting_id:
        return None
    return f"meeting+{meeting_id}@{RESEND_INBOUND_DOMAIN}"


async def _log_meeting_message(supabase, meeting_id: str, *, direction: str, from_email: str,
                                subject: Optional[str] = None, body_text: Optional[str] = None) -> None:
    if not meeting_id:
        return
    try:
        await run_db(lambda: supabase.table("chatty_meeting_messages").insert({
            "meeting_id": meeting_id, "direction": direction, "from_email": from_email,
            "subject": subject, "body_text": body_text,
        }).execute())
    except Exception:
        logger.exception("Failed to log meeting message for meeting %s", meeting_id)


# ---------------------------------------------------------------------------
# Function declarations - plain OpenAI tool-schema dicts (LiteLLM translates
# these into each provider's own native function-calling format, including
# Gemini's), not google-genai's Schema/FunctionDeclaration types.
# ---------------------------------------------------------------------------


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


DECLARATIONS: list[dict] = [
    _tool(
        "create_calendar_event",
        "Create and confirm a Google Calendar event. STRICT RULE: DO NOT CALL this tool when the visitor only confirms or selects a time slot! "
        "You must FIRST reply in chat confirming the time is held, ask for the visitor's full name and real email address, and wait for their reply. "
        "Call this tool ONLY after the visitor has provided their real full name and real email address in the chat conversation. "
        "Times should be ISO 8601 in the user's local timezone (e.g. '2026-05-12T15:00:00').",
        {
            "summary": {"type": "string", "description": "Event title, formatted as 'Demo Meeting with <Visitor Full Name>'."},
            "start": {"type": "string", "description": "ISO 8601 start datetime."},
            "end": {"type": "string", "description": "ISO 8601 end datetime."},
            "description": {"type": "string", "description": "Optional event description."},
            "location": {"type": "string", "description": "Optional physical/virtual location."},
            "attendees": {"type": "array", "items": {"type": "string"}, "description": "List of attendee email addresses. Must contain the visitor's verified email address provided in chat."},
            "visitor_name": {"type": "string", "description": "Full name of the visitor attending the meeting."},
            "verification_code": {"type": "string", "description": "6-digit email OTP verification code provided by the visitor (required if email verification is enabled on the chatbot)."},
            "color_id": {"type": "string", "description": "Optional Google Calendar event colorId ('1' to '11'). Omit to automatically select multiple colors matching the topic or rotating palette."},
            "all_day": {"type": "boolean", "description": "True for all-day events; start/end then become dates."},
        },
        ["summary", "start", "end", "attendees"],
    ),
    _tool(
        "check_calendar_availability",
        "Free/busy query - returns intervals when the user is busy in a "
        "given window. Useful for 'am I free Tuesday at 3pm?'.",
        {
            "start": {"type": "string", "description": "ISO 8601 start of the window."},
            "end": {"type": "string", "description": "ISO 8601 end of the window."},
        },
        ["start", "end"],
    ),
    _tool(
        "get_available_slots",
        "Returns real, guaranteed-bookable meeting slots - already computed to respect "
        "business hours, working days, buffer time, minimum notice, and daily/weekly "
        "meeting caps. ALWAYS call this to find open times or alternatives; NEVER compute "
        "or guess available times yourself from raw calendar data.",
        {
            "near": {
                "type": "string",
                "description": "ISO 8601 datetime the visitor asked for in the VISITOR'S LOCAL TIMEZONE (e.g. '2026-09-10T14:00:00+05:30' or '2026-09-10T14:00:00'). "
                                "Do NOT convert to UTC or append 'Z' when the visitor is in a non-UTC timezone. Returned slots are sorted by closeness to this.",
            },
            "count": {"type": "integer", "description": "How many slots to return (default 5)."},
        },
        [],
    ),
    _tool(
        "list_outlook_events",
        "List Outlook calendar events. Optional days_ahead window similar to "
        "the Google Calendar tool.",
        {
            "calendar_id": {"type": "string", "description": "Optional calendar ID (default: primary)."},
            "days_ahead": {"type": "integer", "description": "Lookahead window (default 7)."},
            "limit": {"type": "integer", "description": "Max events (default 25)."},
        },
        [],
    ),
    _tool(
        "create_outlook_event",
        "Create and confirm an Outlook/Teams calendar event. STRICT RULE: DO NOT CALL this tool when the visitor only confirms or selects a time slot! "
        "You must FIRST reply in chat confirming the time is held, ask for the visitor's full name and real email address, and wait for their reply. "
        "Call this tool ONLY after the visitor has provided their real full name and real email address in the chat conversation. "
        "Times in ISO 8601 in user's local timezone.",
        {
            "subject": {"type": "string", "description": "Event title, formatted as 'Demo Meeting with <Visitor Full Name>'."},
            "start": {"type": "string", "description": "ISO 8601 start datetime."},
            "end": {"type": "string", "description": "ISO 8601 end datetime."},
            "body": {"type": "string", "description": "Optional description."},
            "location": {"type": "string", "description": "Optional location."},
            "attendees": {"type": "array", "items": {"type": "string"}, "description": "List of attendee emails. Must contain the visitor's verified email address provided in chat."},
            "visitor_name": {"type": "string", "description": "Full name of the visitor attending the meeting."},
            "verification_code": {"type": "string", "description": "6-digit email OTP verification code provided by the visitor (required if email verification is enabled on the chatbot)."},
            "is_all_day": {"type": "boolean", "description": "All-day event."},
            "calendar_id": {"type": "string", "description": "Optional non-default calendar."},
            "online_meeting": {"type": "boolean", "description": "Set true to create a Microsoft Teams online meeting and generate a join link."},
        },
        ["subject", "start", "end", "attendees"],
    ),
    _tool(
        "create_lead",
        "Record visitor details (name, email, phone, company, job_title, country, industry, budget, etc.) as a business lead. "
        "Call this when the visitor shares their contact info, or after booking a meeting. ",
        {
            "bot_id": {"type": "string", "description": "UUID of the chatbot widget."},
            "name": {"type": "string", "description": "Visitor's full name."},
            "email": {"type": "string", "description": "Visitor's email address."},
            "phone": {"type": "string", "description": "Visitor's phone number."},
            "company": {"type": "string", "description": "Visitor's company name."},
            "job_title": {"type": "string", "description": "Visitor's job title."},
            "country": {"type": "string", "description": "Visitor's country."},
            "industry": {"type": "string", "description": "Visitor's industry."},
            "budget": {"type": "string", "description": "Visitor's budget."},
        },
        ["bot_id", "name", "email"],
    ),
    _tool(
        "reschedule_meeting",
        "Move an existing booked meeting to a new time. Use when a visitor with an existing "
        "booking asks to reschedule. Call get_available_slots first to find a real open time, "
        "then call this with that exact time - never guess a new time yourself.",
        {
            "visitor_email": {"type": "string", "description": "The email address the original meeting was booked under."},
            "new_start": {"type": "string", "description": "ISO 8601 new start datetime, from get_available_slots."},
            "new_end": {"type": "string", "description": "ISO 8601 new end datetime, from get_available_slots."},
        },
        ["visitor_email", "new_start", "new_end"],
    ),
    _tool(
        "cancel_meeting",
        "Cancel an existing booked meeting entirely. Use only when a visitor with an existing "
        "booking clearly wants to cancel - not reschedule. Confirm that intent before calling this; "
        "it can't be undone from the chat.",
        {
            "visitor_email": {"type": "string", "description": "The email address the original meeting was booked under."},
        },
        ["visitor_email"],
    ),
    _tool(
        "lookup_woocommerce_order",
        "Look up a real-time WooCommerce order status, tracking numbers, carrier links, customer-visible merchant notes, line items, and refund breakdowns (Read-Only). "
        "STRICT SECURITY RULE: You MUST require and pass either the customer's billing `email` or `phone` number alongside `order_number` to verify ownership before order details or tracking links are returned. "
        "If the customer forgot their `order_number`, you may omit `order_number` ONLY IF you pass BOTH `email` AND `phone` together.",
        {
            "order_number": {"type": "string", "description": "The order number or ID (e.g. '1042' or '#1042'). Optional ONLY if both email and phone are provided."},
            "email": {"type": "string", "description": "Customer billing email address used on the order for identity verification."},
            "phone": {"type": "string", "description": "Customer billing phone number (or last 4-6 digits) for identity verification."},
        },
        [],
    ),
    _tool(
        "search_woocommerce_products",
        "Search and filter the live WooCommerce product catalog using real-time REST API filters and indexed inventory (Read-Only). "
        "Call this tool whenever a visitor asks to filter products by price range (e.g. 'under $50', 'between $20 and $100'), "
        "asks what is on sale/discounted, asks for products in a specific category, searches by SKU or product ID, "
        "filters by size/color/attribute, asks for cheapest/newest/most popular items, or asks about a specific product not already shown in context. "
        "Returns live prices, sale prices, stock status, variations, and `product_card_token` (`[PRODUCT_CARD:{...}]`) strings to include in your reply.",
        {
            "query": {"type": "string", "description": "Keyword, product name, brand, or model to search for (optional if filtering by price/category/on_sale)."},
            "product_id": {"type": "string", "description": "Exact WooCommerce product ID if looking up one specific product."},
            "sku": {"type": "string", "description": "Exact or partial product/variation SKU (e.g. 'WC-104')."},
            "category": {"type": "string", "description": "Product category name or slug (e.g. 'Hoodies', 'Skincare', 'Accessories')."},
            "tag": {"type": "string", "description": "Product tag name or slug."},
            "min_price": {"type": "number", "description": "Minimum price filter in store currency (e.g. 20 for $20+)."},
            "max_price": {"type": "number", "description": "Maximum price filter in store currency (e.g. 50 for 'under $50')."},
            "on_sale": {"type": "boolean", "description": "Set true when visitor asks for discounted / on-sale items."},
            "featured": {"type": "boolean", "description": "Set true when visitor asks for featured or best-selling products."},
            "in_stock_only": {"type": "boolean", "description": "Default true. Set false only if visitor explicitly asks about out-of-stock items."},
            "attribute_filter": {"type": "string", "description": "Size, color, material, or variation option to filter by (e.g. 'XL', 'Black', 'Cotton')."},
            "sort_by": {
                "type": "string",
                "enum": ["relevance", "price_asc", "price_desc", "popularity", "rating", "newest", "date"],
                "description": "Sort order: 'price_asc' (cheapest first), 'price_desc' (most expensive), 'popularity', 'rating', 'newest'/'date', or 'relevance'.",
            },
            "limit": {"type": "integer", "description": "Maximum number of products to return (1 to 6, default 4)."},
        },
        [],
    ),
    _tool(
        "get_woocommerce_store_info",
        "Inspect live read-only WooCommerce store metadata across all buyer-useful endpoints: product variations, categories, tags, global attributes (sizes/colors/brands), customer reviews, shipping zones/locations/rates, enabled checkout payment methods, store tax/currency/unit settings, or validate a specific coupon/promo code.",
        {
            "info_type": {
                "type": "string",
                "enum": [
                    "variations",
                    "categories",
                    "tags",
                    "attributes",
                    "coupon",
                    "reviews",
                    "shipping",
                    "payment_methods",
                    "taxes_and_policies",
                ],
                "description": (
                    "Type of live store info to fetch: "
                    "'variations' (live variations for a product_id and optional variation_id), "
                    "'categories' (all product categories & counts, or a specific category_id), "
                    "'tags' (all product tags, or a specific tag_id), "
                    "'attributes' (global store attributes like Size, Color, Brand & their terms, or specific attribute_id / term_id), "
                    "'coupon' (verify a specific coupon_code or coupon_id), "
                    "'reviews' (approved customer reviews for a product_id/product_name or a specific review_id), "
                    "'shipping' (shipping zones, covered countries/states, shipping methods/rates & shipping classes, or a specific zone_id), "
                    "'payment_methods' (enabled checkout payment gateways like Stripe, PayPal, COD, Klarna, or a specific gateway_id), "
                    "or 'taxes_and_policies' (store currency, weight/dimension units, and regional tax/VAT rates)."
                ),
            },
            "coupon_code": {"type": "string", "description": "Required when info_type='coupon' (unless coupon_id is passed). The exact promo/coupon code the visitor asked to verify (e.g. 'SAVE20')."},
            "coupon_id": {"type": "string", "description": "Optional numeric coupon ID when info_type='coupon'."},
            "product_id": {"type": "string", "description": "Numeric WooCommerce product ID (used for info_type='variations' or 'reviews')."},
            "product_name": {"type": "string", "description": "Optional when info_type='reviews'. Product name if numeric product_id is not known."},
            "variation_id": {"type": "string", "description": "Optional specific variation ID when info_type='variations'."},
            "category_id": {"type": "string", "description": "Optional specific category ID when info_type='categories'."},
            "tag_id": {"type": "string", "description": "Optional specific tag ID when info_type='tags'."},
            "attribute_id": {"type": "string", "description": "Optional specific attribute ID when info_type='attributes'."},
            "term_id": {"type": "string", "description": "Optional specific attribute term ID when info_type='attributes' and attribute_id is set."},
            "review_id": {"type": "string", "description": "Optional specific review ID when info_type='reviews'."},
            "zone_id": {"type": "string", "description": "Optional specific shipping zone ID when info_type='shipping'."},
            "gateway_id": {"type": "string", "description": "Optional specific payment gateway ID (e.g. 'stripe', 'cod') when info_type='payment_methods'."},
        },
        ["info_type"],
    ),
    _tool(
        "lookup_woocommerce_customer",
        "Look up a customer's WooCommerce profile (`GET /customers/{id}` or by verified email) in Read-Only mode. "
        "STRICT SECURITY RULE: Never allow customers to access arbitrary customer IDs. You MUST pass the customer's verified `email` (and/or `phone` alongside `customer_id`) so the server can verify ownership before returning any profile data.",
        {
            "customer_id": {"type": "string", "description": "Optional numeric WooCommerce customer ID (`GET /customers/{id}`). Ownership is strictly verified against email/phone."},
            "email": {"type": "string", "description": "Customer's email address for identity verification and lookup."},
            "phone": {"type": "string", "description": "Customer's billing phone number for identity verification."},
        },
        [],
    ),
    _tool(
        "update_visitor_timezone",
        "Update the visitor's active timezone for this conversation and appointment scheduling. "
        "Call this whenever a visitor mentions, updates, or changes their timezone, city, or location in chat "
        "(e.g. 'I am in Tokyo now', 'my timezone is London / GMT', 'change timezone to America/New_York', 'I'm in PST', 'switch to EST'). "
        "Returns the normalized IANA timezone, current local time, and details of any currently booked meetings "
        "converted to the new timezone, so you can proactively ask if they want to reschedule or keep their meeting.",
        {
            "timezone": {
                "type": "string",
                "description": "The requested timezone name or city (e.g. 'Asia/Tokyo', 'Europe/London', 'America/New_York', 'PST', 'EST', 'Tokyo', 'London', 'Colombo', 'Sydney', 'Paris').",
            },
            "visitor_email": {
                "type": "string",
                "description": "Optional email address if already known, used to look up existing booked meetings.",
            },
        },
        ["timezone"],
    ),
    _tool(
        "create_payment_checkout",
        "Generate a secure, hosted payment checkout link (Stripe, Polar.sh, or PayPal) so the visitor can purchase a catalog product or approved service directly in the chat. "
        "Always supply `product_id` or `sku` for catalog products so the authoritative catalog price is enforced server-side. "
        "Returns a `checkout_card_token` (`[CHECKOUT_LINK:...]`) which automatically renders an interactive payment card in the chat widget.",
        {
            "title": {
                "type": "string",
                "description": "Product, plan, or service name (e.g. 'Pro Plan Subscription', 'Onboarding Package').",
            },
            "product_id": {
                "type": "string",
                "description": "Catalog product ID or WooCommerce product ID for authoritative server-side pricing.",
            },
            "sku": {
                "type": "string",
                "description": "Catalog SKU for authoritative server-side pricing.",
            },
            "amount_dollars": {
                "type": "number",
                "description": "Price in major currency units / dollars (only used if bot explicitly allows custom checkout amounts; ignored in favor of catalog DB price when product matches).",
            },
            "currency": {
                "type": "string",
                "description": "3-letter ISO currency code (default: 'USD').",
            },
            "customer_email": {
                "type": "string",
                "description": "Customer email address for receipt delivery and checkout pre-fill.",
            },
            "customer_name": {
                "type": "string",
                "description": "Customer full name if known.",
            },
        },
        ["title"],
    ),
]


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def _need_google(user: dict[str, Any]) -> dict[str, Any] | None:
    if not user.get("google_access_token"):
        return {
            "error": "Google not connected. Ask the user to visit /dashboard/integrations to connect their Google account.",
        }
    return None


def _need_microsoft(
    user: dict[str, Any], *, required_scope: Optional[str] = None
) -> dict[str, Any] | None:
    """Guard a Microsoft tool call.

    Returns None if everything's good, or a dict with an `error` describing
    what the user must do.  When `required_scope` is given (e.g.
    "Calendars.ReadWrite"), checks the granted scope set stored at connect
    time. If the scope wasn't granted, Graph would return either 403 or
    a silent empty result - neither is useful to the user. Surface the real
    fix instead: "reconnect Microsoft."
    """
    if not user.get("microsoft_access_token"):
        return {
            "error": "Microsoft not connected. Ask the user to visit /dashboard/integrations to connect their Microsoft 365 account.",
        }
    if required_scope:
        granted = (user.get("microsoft_scopes") or "").lower()
        # Graph returns scopes space-separated (or comma in some flows).
        if required_scope.lower() not in granted:
            return {
                "error": (
                    f"Microsoft is connected but the '{required_scope}' "
                    "permission was not granted. Tell the user: 'Your "
                    "Microsoft connection is missing calendar/contacts "
                    "permission. Please go to /dashboard/integrations, "
                    "click Disconnect Microsoft, then Connect Microsoft "
                    "again - the new consent screen will ask for the "
                    "calendar and contacts permissions.'"
                ),
            }
    return None


def _parse_iso(s: str) -> datetime:
    # Accept ISO with offset, "...Z", space separator, or date-only.
    s = (s or "").strip()
    if not s:
        raise ValueError("empty datetime")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    for candidate in (s, s.replace(" ", "T"), s + "T00:00:00"):
        try:
            return datetime.fromisoformat(candidate)
        except ValueError:
            continue
    raise ValueError(f"unparseable datetime: {s!r}")


def _format_invitation_time(start_str: str, tz_name: Optional[str]) -> str:
    """Formats a meeting datetime for calendar invitations: simple time aligned with the
    user's timezone, with the timezone in brackets.
    e.g. 'Thursday, September 10, 2026 at 10:00 AM (Asia/Colombo)'
    """
    if not start_str:
        return ""
    clean_str = str(start_str).strip()
    raw_tz = (tz_name or "UTC").strip()
    if raw_tz.startswith("(") and raw_tz.endswith(")"):
        raw_tz = raw_tz[1:-1].strip()
    target_tz_str = raw_tz if not raw_tz.startswith("GMT") else "UTC"

    # If it already contains the bracketed timezone, return as is
    if f"({target_tz_str})" in clean_str:
        return clean_str

    try:
        import pytz
        target_tz = pytz.timezone(target_tz_str)
        dt = _parse_iso(clean_str)
        if dt.tzinfo is None:
            dt = target_tz.localize(dt)
        else:
            dt = dt.astimezone(target_tz)
        hour12 = dt.hour % 12 or 12
        ampm = "AM" if dt.hour < 12 else "PM"
        formatted_dt = f"{dt.strftime('%A, %B')} {dt.day}, {dt.year} at {hour12}:{dt.minute:02d} {ampm}"
        return f"{formatted_dt} ({target_tz_str})"
    except Exception:
        if "(" in clean_str and ")" in clean_str:
            return clean_str
        return f"{clean_str} ({target_tz_str})" if target_tz_str else clean_str


async def _create_calendar_event(args: dict, user: dict, supabase, context: Optional[dict] = None) -> dict:
    bot = (context or {}).get("bot") or {}
    table = user.get("_table") or "users"
    target_user = user
    if table == "users" and bot.get("google_connected_account_id"):
        try:
            target_user, table = await g.resolve_account_user(supabase, user, bot.get("google_connected_account_id"))
        except Exception:
            target_user, table = user, "users"

    if g_err := _need_google(target_user):
        return g_err
    tz_override = None
    if context:
        tz_override = context.get("visitor_timezone") or context.get("bot_timezone")
    if not tz_override and args.get("_owner_timezone"):
        tz_override = args.get("_owner_timezone")
    desc = args.get("description") or "Scheduled via AI Assistant"
    if args.get("start") and tz_override and "Time:" not in desc:
        time_label = _format_invitation_time(args["start"], tz_override)
        if time_label:
            desc = f"{desc}\n\nTime: {time_label}"
    calendar_id = args.get("calendar_id") or bot.get("google_calendar_id") or "primary"
    color_id = args.get("color_id") or bot.get("google_calendar_color") or "auto_multiple"
    return await g.create_calendar_event(
        supabase,
        target_user,
        summary=args.get("summary") or "",
        start=args.get("start") or "",
        end=args.get("end") or "",
        description=desc,
        location=args.get("location"),
        attendees=list(args.get("attendees") or []) or None,
        all_day=bool(args.get("all_day")),
        calendar_id=calendar_id,
        timezone_override=tz_override,
        color_id=color_id,
        table=table,
    )


async def check_bot_meeting_quota(
    bot_id: str,
    target_dt: datetime,
    bot: dict[str, Any],
    supabase,
) -> Optional[dict[str, Any]]:
    """Check if the bot has hit max_daily_meetings or max_weekly_meetings for target_dt."""
    max_daily = int(bot.get("max_daily_meetings") or 0)
    max_weekly = int(bot.get("max_weekly_meetings") or 0)
    if not max_daily and not max_weekly:
        return None

    # Normalise target_dt to UTC
    if target_dt.tzinfo is not None:
        target_utc = target_dt.astimezone(timezone.utc)
    else:
        target_utc = target_dt.replace(tzinfo=timezone.utc)

    # Day window in UTC
    day_start = target_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)

    if max_daily:
        try:
            res = await run_db(lambda: supabase.table("chatty_meetings")
                .select("id", count="exact")
                .eq("bot_id", bot_id)
                .neq("status", "cancelled")
                .gte("start_time", day_start.isoformat())
                .lt("start_time", day_end.isoformat())
                .execute())
            count_day = res.count if res and res.count is not None else len(res.data or [])
            if count_day >= max_daily:
                return {
                    "limit_reached": True,
                    "reason": "daily_limit",
                    "max_daily_meetings": max_daily,
                    "count": count_day,
                    "message": (
                        f"Daily meeting limit of {max_daily} reached for this date. "
                        "This day is at full capacity. Please proactively suggest open slots on the next available business day."
                    ),
                }
        except Exception:
            logger.exception("Failed checking daily meeting quota")

    if max_weekly:
        # Week window (Monday to Sunday)
        week_start = (target_utc - timedelta(days=target_utc.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        week_end = week_start + timedelta(days=7)
        try:
            res_w = await run_db(lambda: supabase.table("chatty_meetings")
                .select("id", count="exact")
                .eq("bot_id", bot_id)
                .neq("status", "cancelled")
                .gte("start_time", week_start.isoformat())
                .lt("start_time", week_end.isoformat())
                .execute())
            count_week = res_w.count if res_w and res_w.count is not None else len(res_w.data or [])
            if count_week >= max_weekly:
                return {
                    "limit_reached": True,
                    "reason": "weekly_limit",
                    "max_weekly_meetings": max_weekly,
                    "count": count_week,
                    "message": (
                        f"Weekly meeting limit of {max_weekly} reached for this week. "
                        "This week is at full capacity. Please proactively suggest open slots in the following week."
                    ),
                }
        except Exception:
            logger.exception("Failed checking weekly meeting quota")

    return None


async def _check_calendar_availability(args: dict, user: dict, supabase, context: Optional[dict] = None) -> dict:
    if g_err := _need_google(user):
        return g_err
    try:
        time_min = _parse_iso(args.get("start") or "")
        time_max = _parse_iso(args.get("end") or "")
        fallback_tz_str = (context or {}).get("visitor_timezone") or "UTC"
        if time_min.tzinfo is None:
            try:
                time_min = pytz.timezone(fallback_tz_str).localize(time_min)
            except Exception:
                time_min = time_min.replace(tzinfo=timezone.utc)
        if time_max.tzinfo is None:
            try:
                time_max = pytz.timezone(fallback_tz_str).localize(time_max)
            except Exception:
                time_max = time_max.replace(tzinfo=timezone.utc)
    except ValueError:
        return {"error": (
            "Invalid time format. Call this again with 'start' and 'end' as ISO 8601 "
            "datetimes INCLUDING the timezone offset, e.g. '2026-06-25T09:00:00+05:30'."
        )}
    if time_max <= time_min:
        return {"error": "'end' must be after 'start' - use a 30-minute window."}

    # Quota check if bot configuration is available in context
    if context and context.get("bot_id") and context.get("bot"):
        quota_err = await check_bot_meeting_quota(context["bot_id"], time_min, context["bot"], supabase)
        if quota_err:
            return {
                "busy": {"primary": [{"start": time_min.isoformat(), "end": time_max.isoformat()}]},
                **quota_err,
            }

    try:
        return await g.check_calendar_availability(
            supabase, user, time_min=time_min, time_max=time_max,
        )
    except g.GoogleNotConnected:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("check_calendar_availability failed")
        return {"error": f"availability check failed: {exc}"}


async def _get_available_slots(args: dict, user: dict, supabase, context: Optional[dict] = None) -> dict:
    bot = (context or {}).get("bot")
    if not bot:
        return {"error": "Scheduling isn't configured for this conversation."}

    from plugins import availability_engine as avail

    owner_tz_str = avail.resolve_owner_timezone(bot, user)
    visitor_tz_str = (context or {}).get("visitor_timezone") or owner_tz_str
    now_utc = datetime.now(tz=timezone.utc)
    near_utc = None
    if args.get("near"):
        try:
            raw_near = str(args["near"]).strip()
            # When the visitor is in a non-UTC timezone, LLMs sometimes mistakenly append 'Z'
            # to a wall-clock time in the visitor's local timezone (e.g. '2026-10-26T14:00:00Z' for 2 PM Colombo).
            if (
                raw_near.endswith("Z")
                and (context or {}).get("visitor_timezone")
                and str((context or {}).get("visitor_timezone")).strip().upper() not in ("UTC", "GMT", "ETC/UTC")
            ):
                raw_near = raw_near[:-1]
            near_dt = _parse_iso(raw_near)
            if near_dt.tzinfo is None:
                try:
                    target_tz = pytz.timezone(visitor_tz_str)
                    near_dt = target_tz.localize(near_dt)
                except Exception:
                    near_dt = near_dt.replace(tzinfo=timezone.utc)
            near_utc = near_dt.astimezone(timezone.utc)
        except ValueError:
            near_utc = None
    count = max(1, min(int(args.get("count") or 5), 10))

    bot_id = (context or {}).get("bot_id") or bot.get("id")
    try:
        # get_bookable_members always includes the owner (if their own
        # calendar is connected) plus any teammate opted into round-robin
        # for this bot - with zero team members configured this is just the
        # owner, and get_team_available_slots then behaves identically to
        # the old single-calendar path.
        members = await avail.get_bookable_members(supabase, bot_id, bot, user)
        if not members:
            use_ms_calendar = (bot.get("meeting_provider") or "google_meet") == "teams"
            return _need_microsoft(user, required_scope="Calendars.ReadWrite") if use_ms_calendar else _need_google(user)
        slots = await avail.get_team_available_slots(
            supabase, bot_id=bot_id, bot=bot, members=members, owner_tz_str=owner_tz_str,
            now_utc=now_utc, visitor_tz_str=visitor_tz_str,
            near_utc=near_utc, max_results=count,
        )
    except (g.GoogleNotConnected, ms.MicrosoftNotConnected):
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("get_available_slots failed")
        return {"error": f"availability check failed: {exc}"}

    if not slots:
        return {
            "slots": [],
            "exact_requested_time_available": False,
            "message": "No open slots found in the next few weeks - the calendar is fully booked "
                       "within business hours. Let the visitor know and offer to have someone follow up.",
        }

    if near_utc is not None:
        exact_match = None
        for s in slots:
            try:
                s_dt = _parse_iso(s["start"])
                if abs((s_dt - near_utc).total_seconds()) < 60:
                    exact_match = s
                    s["is_exact_requested_time"] = True
                    break
            except Exception:
                pass

        if exact_match is not None:
            lbl = exact_match.get("visitor_local_label") or exact_match.get("owner_local_label") or exact_match.get("start")
            return {
                "exact_requested_time_available": True,
                "matched_slot": exact_match,
                "message": (
                    f"EXACT REQUESTED TIME IS AVAILABLE: {lbl} ({visitor_tz_str}) IS OPEN! "
                    f"CRITICAL INSTRUCTION: Do NOT say {lbl} is unavailable, even if earlier messages in the conversation history said it wasn't. "
                    f"Do NOT list other times as alternatives when the visitor's requested time is open! "
                    f"Warmly confirm that {lbl} ({visitor_tz_str}) is available and open for them."
                ),
                "slots": slots,
            }
        else:
            slots = sorted(slots, key=lambda x: x.get("start") or "")
            return {
                "exact_requested_time_available": False,
                "message": (
                    f"The exact requested time is not available. Politely offer the open alternative times in `slots` "
                    f"using their `visitor_local_label` ({visitor_tz_str})."
                ),
                "slots": slots,
            }

    return {"slots": slots}


async def _resolve_meeting_host(supabase, meeting: dict, caller_user: dict) -> dict:
    """Whoever's calendar the meeting actually lives on - the round-robin
    assignee (Phase 2) if this meeting has one and it isn't already the
    caller, otherwise the caller (the bot owner, for solo/legacy bookings
    made before assigned_to_email existed)."""
    assigned_email = (meeting.get("assigned_to_email") or "").strip().lower()
    caller_email = (caller_user.get("email") or "").strip().lower()
    if not assigned_email or assigned_email == caller_email:
        return caller_user
    try:
        u_res = await run_db(lambda: supabase.table("users").select("*").ilike(
            "email", assigned_email).limit(1).execute())
        if u_res.data:
            return u_res.data[0]
    except Exception:
        logger.exception("Failed to resolve meeting host %r for reschedule", assigned_email)
    return caller_user


async def _reschedule_meeting(args: dict, user: dict, supabase, context: Optional[dict] = None) -> dict:
    """Widget/visitor-driven reschedule: looks up the visitor's own upcoming
    booking by email, then delegates to the shared core. See
    reschedule_meeting_core for the admin-dashboard equivalent, which
    already has a specific meeting_id and skips this lookup."""
    bot = (context or {}).get("bot")
    bot_id = (context or {}).get("bot_id")
    if not bot or not bot_id:
        return {"error": "Scheduling isn't configured for this conversation."}

    visitor_email = (args.get("visitor_email") or "").strip().lower()
    if not visitor_email:
        return {"error": "visitor_email is required."}

    # Verify session ownership to prevent IDOR / unauthorized calendar changes
    session_id = (context or {}).get("session_id")
    session_lead_ids: set[str] = set()
    if session_id:
        try:
            leads_res = await run_db(lambda: supabase.table("chatty_leads").select("id").eq(
                "bot_id", bot_id).eq("session_id", session_id).execute())
            session_lead_ids = {row["id"] for row in (leads_res.data or []) if row.get("id")}
        except Exception:
            session_lead_ids = set()

    try:
        new_start = _parse_iso(args.get("new_start") or "")
        new_end = _parse_iso(args.get("new_end") or "")
    except ValueError:
        return {"error": "Invalid new_start/new_end - use ISO 8601 datetimes with a timezone offset."}
    fallback_tz_str = (context or {}).get("visitor_timezone") or "UTC"
    if new_start.tzinfo is None:
        try:
            new_start = pytz.timezone(fallback_tz_str).localize(new_start)
        except Exception:
            new_start = new_start.replace(tzinfo=timezone.utc)
    if new_end.tzinfo is None:
        try:
            new_end = pytz.timezone(fallback_tz_str).localize(new_end)
        except Exception:
            new_end = new_end.replace(tzinfo=timezone.utc)
    if new_end <= new_start:
        return {"error": "new_end must be after new_start."}

    try:
        res = await run_db(lambda: supabase.table("chatty_meetings").select("*").eq(
            "bot_id", bot_id).eq("attendee_email", visitor_email).eq(
            "status", "scheduled").order("start_time", desc=True).limit(1).execute())
    except Exception:
        logger.exception("reschedule_meeting lookup failed")
        return {"error": "Couldn't look up that booking right now. Try again in a moment."}
    if not res.data:
        return {"error": "No upcoming booking found for that email. Double-check the email, or book a new meeting instead."}

    meeting = res.data[0]
    is_session_meeting = bool(session_lead_ids and meeting.get("lead_id") in session_lead_ids)

    if not is_session_meeting and context and context.get("source") == "widget":
        return {
            "error": (
                "For security, bookings from previous sessions can only be rescheduled using the link "
                "in your confirmation email, or by replying directly to that email."
            )
        }

    return await reschedule_meeting_core(meeting, new_start, new_end, bot, bot_id, user, supabase)


async def reschedule_meeting_core(
    meeting: dict, new_start: datetime, new_end: datetime,
    bot: dict, bot_id: str, user: dict, supabase, *, performed_by: str = "assistant",
) -> dict:
    """The actual reschedule action, given an already-resolved meeting row -
    shared by the widget tool (_reschedule_meeting, which looks the meeting
    up by visitor email first) and the admin dashboard's reschedule endpoint
    (app/routers/admin.py, which already has the meeting_id)."""
    attendee_email = (meeting.get("attendee_email") or "").strip().lower()
    if not meeting.get("provider_event_id"):
        return {"error": "This booking can't be rescheduled automatically - ask the visitor to contact the team directly."}

    host_user = await _resolve_meeting_host(supabase, meeting, user)
    use_ms_calendar = (bot.get("meeting_provider") or "google_meet") == "teams"

    from plugins import availability_engine as avail
    try:
        # Doesn't exclude the meeting's own current slot from the busy check
        # (Google/Outlook's free-busy responses don't carry event ids to
        # match against) - only matters if the new time overlaps the old
        # one, a rare case, and it fails safe (rejects) rather than unsafe.
        available = await avail.is_slot_available(
            supabase, host_user, bot=bot, use_ms_calendar=use_ms_calendar,
            start_utc=new_start, end_utc=new_end,
        )
    except (g.GoogleNotConnected, ms.MicrosoftNotConnected):
        raise
    except Exception:
        logger.exception("Reschedule conflict check failed")
        available = True  # fail open, same posture as the booking-time guard

    if not available:
        return {
            "error": (
                "That new time isn't available. Call get_available_slots to find a real open "
                "time and offer that to the visitor instead."
            )
        }

    owner_tz_str = avail.resolve_owner_timezone(bot, user)
    try:
        if use_ms_calendar:
            await ms.update_outlook_event(
                supabase, host_user, event_id=meeting["provider_event_id"],
                start=new_start.isoformat(), end=new_end.isoformat(), timezone_override=owner_tz_str,
            )
        else:
            cal_id = bot.get("google_calendar_id") or "primary"
            tbl = host_user.get("_table", "users")
            await g.update_calendar_event(
                supabase, host_user, event_id=meeting["provider_event_id"],
                start=new_start.isoformat(), end=new_end.isoformat(), timezone_override=owner_tz_str,
                calendar_id=cal_id, color_id="5", table=tbl,
            )
    except (g.GoogleNotConnected, ms.MicrosoftNotConnected):
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("reschedule_meeting failed to update the calendar event")
        return {"error": f"Couldn't reschedule the meeting: {exc}"}

    try:
        await run_db(lambda: supabase.table("chatty_meetings").update({
            "start_time": new_start.isoformat(), "end_time": new_end.isoformat(),
        }).eq("id", meeting["id"]).execute())
        await run_db(lambda: supabase.table("chatty_audit_logs").insert({
            "bot_id": bot_id,
            "action": "meeting_rescheduled",
            "details": f"Meeting with {meeting.get('attendee_name') or attendee_email} moved to {new_start.isoformat()}.",
            "performed_by": performed_by,
        }).execute())
    except Exception:
        logger.exception("Failed to update chatty_meetings row after reschedule")

    target_tz = meeting.get("timezone") or bot.get("bot_timezone") or "UTC"
    start_invitation_label = _format_invitation_time(new_start.isoformat(), target_tz)
    tz_bracket = f"({target_tz})"
    summary = meeting.get("title") or "Meeting"
    meeting_id = meeting.get("id")
    reply_to = _meeting_reply_to(meeting_id) if meeting_id else None
    try:
        client_html = notify.build_client_email_html(
            visitor_name=meeting.get("attendee_name") or "Guest", summary=summary,
            start=start_invitation_label, timezone_label=tz_bracket,
            meeting_link=meeting.get("meeting_link") or "", provider=meeting.get("provider") or "google_meet",
        )
        client_subject = f"Meeting Rescheduled: {summary}"
        await notify.deliver_email(
            supabase=supabase, owner_user=host_user, to=attendee_email,
            subject=client_subject, html=client_html, reply_to=reply_to,
        )
        if meeting_id:
            await _log_meeting_message(supabase, meeting_id, direction="outbound",
                                        from_email=notify.RESEND_EMAIL_FROM, subject=client_subject, body_text=client_html)
        admin_html = notify.build_admin_email_html(
            visitor_name=meeting.get("attendee_name") or "Guest", visitor_email=attendee_email,
            summary=summary, start=start_invitation_label, timezone_label=tz_bracket,
            meeting_link=meeting.get("meeting_link") or "", provider=meeting.get("provider") or "google_meet",
        )
        # Same "notify the real owner, not necessarily whoever's calendar
        # this lives on" reasoning as _process_widget_booking's admin email.
        owner_email = user.get("email") or "admin@personaliai.com"
        owner_auth_id = bot.get("user_id")
        if owner_auth_id and owner_auth_id != user.get("auth_user_id"):
            try:
                owner_res = await run_db(lambda: supabase.table("users").select("email").eq(
                    "auth_user_id", owner_auth_id).limit(1).execute())
                if owner_res.data and owner_res.data[0].get("email"):
                    owner_email = owner_res.data[0]["email"]
            except Exception:
                logger.exception("Failed to resolve bot owner's email for reschedule admin notification")
        await notify.deliver_email(
            supabase=supabase, owner_user=user, to=owner_email,
            subject=f"Meeting Rescheduled: {meeting.get('attendee_name') or attendee_email}", html=admin_html,
            reply_to=reply_to,
        )
    except Exception:
        logger.exception("Failed to send reschedule notification emails")

    # Dispatch omnichannel notification to chat channels (Telegram, WhatsApp, SMS, Messenger, Instagram, TikTok)
    try:
        from app.services.omnichannel import dispatch_channel_booking_notification
        meeting_session_id = None
        lead_id = meeting.get("lead_id")
        if lead_id:
            l_res = await run_db(lambda: supabase.table("chatty_leads").select("session_id").eq("id", lead_id).limit(1).execute())
            if l_res.data and l_res.data[0].get("session_id"):
                meeting_session_id = l_res.data[0]["session_id"]
        if not meeting_session_id and attendee_email:
            l_res = await run_db(lambda: supabase.table("chatty_leads").select("session_id").eq("bot_id", bot_id).eq("email", attendee_email).order("created_at", desc=True).limit(1).execute())
            if l_res.data and l_res.data[0].get("session_id"):
                meeting_session_id = l_res.data[0]["session_id"]

        if meeting_session_id and any(meeting_session_id.startswith(p) for p in ("tg:", "wa:", "sms:", "fb:", "ig:", "tt:")):
            resched_data = {
                **meeting,
                "start_time": new_start.isoformat(),
                "end_time": new_end.isoformat(),
                "formatted_time": start_invitation_label,
            }
            await dispatch_channel_booking_notification(
                supabase,
                bot_id=bot_id,
                session_id=meeting_session_id,
                meeting_data=resched_data,
                event_type="rescheduled",
            )
            logger.info("Dispatched omnichannel reschedule notification to session %s", meeting_session_id)
    except Exception:
        logger.exception("Failed to dispatch omnichannel reschedule notification to chat channel")

    return {
        "success": True,
        "message": f"Meeting rescheduled to {start_invitation_label}.",
        "meeting_link": meeting.get("meeting_link"),
    }


async def _cancel_meeting(args: dict, user: dict, supabase, context: Optional[dict] = None) -> dict:
    """Widget/visitor-driven cancellation: looks up the visitor's own upcoming
    booking by email, then delegates to the shared core. See cancel_meeting_core
    for the admin-dashboard equivalent, which already has a specific meeting_id."""
    bot = (context or {}).get("bot")
    bot_id = (context or {}).get("bot_id")
    if not bot or not bot_id:
        return {"error": "Scheduling isn't configured for this conversation."}

    visitor_email = (args.get("visitor_email") or "").strip().lower()
    if not visitor_email:
        return {"error": "visitor_email is required."}

    # Verify session ownership to prevent IDOR / unauthorized calendar changes
    session_id = (context or {}).get("session_id")
    session_lead_ids: set[str] = set()
    if session_id:
        try:
            leads_res = await run_db(lambda: supabase.table("chatty_leads").select("id").eq(
                "bot_id", bot_id).eq("session_id", session_id).execute())
            session_lead_ids = {row["id"] for row in (leads_res.data or []) if row.get("id")}
        except Exception:
            session_lead_ids = set()

    try:
        res = await run_db(lambda: supabase.table("chatty_meetings").select("*").eq(
            "bot_id", bot_id).eq("attendee_email", visitor_email).eq(
            "status", "scheduled").order("start_time", desc=True).limit(1).execute())
    except Exception:
        logger.exception("cancel_meeting lookup failed")
        return {"error": "Couldn't look up that booking right now. Try again in a moment."}
    if not res.data:
        return {"error": "No upcoming booking found for that email. Double-check the email."}

    meeting = res.data[0]
    is_session_meeting = bool(session_lead_ids and meeting.get("lead_id") in session_lead_ids)

    if not is_session_meeting and context and context.get("source") == "widget":
        return {
            "error": (
                "For security, bookings from previous sessions can only be cancelled using the link "
                "in your confirmation email, or by replying directly to that email."
            )
        }

    return await cancel_meeting_core(meeting, bot, bot_id, user, supabase)


async def cancel_meeting_core(
    meeting: dict, bot: dict, bot_id: str, user: dict, supabase, *, performed_by: str = "assistant",
) -> dict:
    """Cancels a booked meeting: best-effort deletes the underlying
    Google/Outlook calendar event (a missing or already-gone event doesn't
    block cancellation, it just gets logged), flips the DB status to
    'cancelled', and emails both the visitor and the bot owner. Shared by
    the widget tool (_cancel_meeting), the email-reply agent
    (confirm_cancel), and the admin dashboard's cancel-via-status endpoint
    (app/routers/admin.py::admin_update_meeting_status)."""
    if meeting.get("status") == "cancelled":
        return {"error": "This meeting is already cancelled."}

    attendee_email = (meeting.get("attendee_email") or "").strip().lower()
    host_user = await _resolve_meeting_host(supabase, meeting, user)
    use_ms_calendar = (bot.get("meeting_provider") or "google_meet") == "teams"

    if meeting.get("provider_event_id"):
        try:
            if use_ms_calendar:
                await ms.delete_outlook_event(supabase, host_user, event_id=meeting["provider_event_id"])
            else:
                cal_id = bot.get("google_calendar_id") or "primary"
                tbl = host_user.get("_table", "users")
                await g.delete_calendar_event(
                    supabase, host_user, event_id=meeting["provider_event_id"],
                    calendar_id=cal_id, table=tbl,
                )
        except (g.GoogleNotConnected, ms.MicrosoftNotConnected):
            raise
        except Exception:
            logger.exception("cancel_meeting failed to delete the calendar event - cancelling anyway")

    try:
        await run_db(lambda: supabase.table("chatty_meetings").update({
            "status": "cancelled",
        }).eq("id", meeting["id"]).execute())
        await run_db(lambda: supabase.table("chatty_audit_logs").insert({
            "bot_id": bot_id,
            "action": "meeting_cancelled",
            "details": f"Meeting with {meeting.get('attendee_name') or attendee_email} cancelled.",
            "performed_by": performed_by,
        }).execute())
    except Exception:
        logger.exception("Failed to update chatty_meetings row after cancellation")
        return {"error": "Couldn't cancel the meeting - try again in a moment."}

    # Meeting fields are ultimately visitor-supplied (via the chat booking
    # flow) - escape before embedding in HTML sent by email.
    title = html.escape(meeting.get("title") or "your meeting")
    start = html.escape(meeting.get("start_time") or "")
    tz_label = html.escape(bot.get("bot_timezone") or "UTC")
    name = html.escape(meeting.get("attendee_name") or "there")
    meeting_id = meeting.get("id")
    reply_to = _meeting_reply_to(meeting_id) if meeting_id else None
    cancel_html = notify.build_cancel_email_html(
        visitor_name=meeting.get("attendee_name") or "there",
        summary=meeting.get("title") or "your meeting",
        start=meeting.get("start_time") or "",
        timezone_label=bot.get("bot_timezone") or "UTC",
    )
    try:
        client_subject = f"Meeting cancelled: {title}"
        await notify.deliver_email(
            supabase=supabase, owner_user=host_user, to=attendee_email,
            subject=client_subject, html=cancel_html, reply_to=reply_to,
        )
        if meeting_id:
            await _log_meeting_message(supabase, meeting_id, direction="outbound",
                                        from_email=notify.RESEND_EMAIL_FROM, subject=client_subject, body_text=cancel_html)
        # Same "notify the real owner, not necessarily whoever's calendar
        # this lives on" reasoning as _process_widget_booking's admin email.
        owner_email = user.get("email") or user.get("google_email") or "admin@personaliai.com"
        owner_auth_id = bot.get("user_id")
        if owner_auth_id and owner_auth_id != user.get("auth_user_id"):
            try:
                owner_res = await run_db(lambda: supabase.table("users").select("email").eq(
                    "auth_user_id", owner_auth_id).limit(1).execute())
                if owner_res.data and owner_res.data[0].get("email"):
                    owner_email = owner_res.data[0]["email"]
            except Exception:
                logger.exception("Failed to resolve bot owner's email for cancellation admin notification")
        await notify.deliver_email(
            supabase=supabase, owner_user=user, to=owner_email,
            subject=f"Meeting cancelled - {meeting.get('attendee_name') or attendee_email}", html=cancel_html,
            reply_to=reply_to,
        )
    except Exception:
        logger.exception("Failed to send cancellation notification emails")

    # Dispatch omnichannel notification to chat channels (Telegram, WhatsApp, SMS, Messenger, Instagram, TikTok)
    try:
        from app.services.omnichannel import dispatch_channel_booking_notification
        meeting_session_id = None
        lead_id = meeting.get("lead_id")
        if lead_id:
            l_res = await run_db(lambda: supabase.table("chatty_leads").select("session_id").eq("id", lead_id).limit(1).execute())
            if l_res.data and l_res.data[0].get("session_id"):
                meeting_session_id = l_res.data[0]["session_id"]
        if not meeting_session_id and attendee_email:
            l_res = await run_db(lambda: supabase.table("chatty_leads").select("session_id").eq("bot_id", bot_id).eq("email", attendee_email).order("created_at", desc=True).limit(1).execute())
            if l_res.data and l_res.data[0].get("session_id"):
                meeting_session_id = l_res.data[0]["session_id"]

        if meeting_session_id and any(meeting_session_id.startswith(p) for p in ("tg:", "wa:", "sms:", "fb:", "ig:", "tt:")):
            await dispatch_channel_booking_notification(
                supabase,
                bot_id=bot_id,
                session_id=meeting_session_id,
                meeting_data=meeting,
                event_type="cancelled",
            )
            logger.info("Dispatched omnichannel cancellation notification to session %s", meeting_session_id)
    except Exception:
        logger.exception("Failed to dispatch omnichannel cancellation notification to chat channel")

    return {"success": True, "message": "Meeting cancelled."}


# ---------------------------------------------------------------------------
# Email reschedule conversation - auto-reply to a visitor's inbound email
# reply about an existing booking (app/routers/webhooks.py::resend_inbound
# calls this right after recording the inbound message). Same "call the
# real tools, never guess a time" discipline as the widget's own booking
# flow, just triggered by an email instead of a chat message, and scoped to
# only the two tools a reschedule conversation actually needs.
# ---------------------------------------------------------------------------

_EMAIL_AGENT_TOOLS: list[dict] = [
    next(d for d in DECLARATIONS if d["function"]["name"] == "get_available_slots"),
    _tool(
        "confirm_reschedule",
        "Finalize rescheduling the meeting to a specific NEW time the visitor has clearly confirmed in "
        "this email thread. Call this ONLY once - never on a vague or ambiguous reply, and never with a "
        "guessed time; only a time get_available_slots actually returned.",
        {
            "new_start": {"type": "string", "description": "ISO 8601 confirmed new start datetime, from get_available_slots."},
            "new_end": {"type": "string", "description": "ISO 8601 confirmed new end datetime, from get_available_slots."},
        },
        ["new_start", "new_end"],
    ),
    _tool(
        "confirm_cancel",
        "Cancel the meeting entirely. Call this ONLY once the visitor has clearly confirmed in this "
        "email thread that they want to cancel - not reschedule.",
        {},
        [],
    ),
]

# Guardrails against a runaway auto-reply loop (e.g. an out-of-office
# auto-responder replying to our own auto-reply, back and forth forever):
# stop auto-replying once a meeting's thread gets this long, and cap how
# many tool-calling rounds a single reply can take.
_MAX_EMAIL_THREAD_MESSAGES = 12
_MAX_EMAIL_TOOL_ROUNDS = 4


async def handle_meeting_email_reply(supabase, meeting: dict, inbound_from_email: str) -> None:
    """Best-effort: any failure here is logged, never raised - a broken
    auto-reply must not break inbound capture itself, which already
    succeeded by the time this is called."""
    bot_id = meeting.get("bot_id")
    meeting_id = meeting.get("id")
    if not bot_id or not meeting_id:
        return

    try:
        from plugins import ai_client
        from plugins import availability_engine as avail

        res_bot = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", bot_id).execute())
        if not res_bot.data:
            return
        bot = res_bot.data[0]
        if not bot.get("calendar_scheduling_enabled"):
            return  # scheduling turned off since this meeting was booked - don't offer to reschedule

        res_thread = await run_db(lambda: supabase.table("chatty_meeting_messages").select("*").eq(
            "meeting_id", meeting_id).order("created_at", desc=False).execute())
        thread = res_thread.data or []
        if len(thread) > _MAX_EMAIL_THREAD_MESSAGES:
            logger.info("Meeting %s email thread exceeded %d messages - skipping auto-reply.", meeting_id, _MAX_EMAIL_THREAD_MESSAGES)
            return

        res_owner = await run_db(lambda: supabase.table("users").select("*").eq("auth_user_id", bot["user_id"]).execute())
        if not res_owner.data:
            return
        owner_user = res_owner.data[0]
        host_user = await _resolve_meeting_host(supabase, meeting, owner_user)
        owner_tz_str = avail.resolve_owner_timezone(bot, owner_user)
        now_local = datetime.now(timezone.utc).astimezone(pytz.timezone(owner_tz_str))

        history: list[dict] = []
        for m in thread:
            content = (m.get("body_text") or "").strip()
            if not content:
                continue
            role = "user" if m.get("direction") == "inbound" else "assistant"
            history.append({"role": role, "content": content[:4000]})

        system_prompt = (
            f"You're replying by email on behalf of {bot.get('name') or 'the business'} about an existing "
            f"meeting booking.\n"
            f"Meeting: \"{meeting.get('title') or 'Meeting'}\" currently scheduled for "
            f"{meeting.get('start_time')} ({bot.get('bot_timezone') or 'UTC'}). "
            f"Visitor: {meeting.get('attendee_name') or 'Guest'} <{meeting.get('attendee_email')}>.\n"
            f"Current time: {now_local.strftime('%A, %B %d, %Y %H:%M')} ({owner_tz_str}).\n\n"
            "Help them reschedule or cancel if that's what they want; answer briefly if it's something else.\n"
            "- NEVER invent or guess a time yourself. Call get_available_slots (with `near` set to whatever "
            "time they proposed, in the business's own timezone above) to get REAL options, and only offer "
            "times it actually returned.\n"
            "- Only call confirm_reschedule once they've clearly confirmed ONE specific time - never on a "
            "vague reply; ask a clarifying question instead.\n"
            "- Only call confirm_cancel once they've clearly said they want to cancel (not reschedule) - "
            "if it's ambiguous, ask which they'd prefer instead of guessing.\n"
            "- Keep the reply a short, plain, professional email body - no subject line, no signature block.\n"
            "- If this isn't about scheduling at all, write a brief reply saying a team member will follow "
            "up, and don't call any tool."
        )

        messages = [{"role": "system", "content": system_prompt}] + history
        primary_model = ai_client.resolve_gemini_model(MODEL_NAME)
        fallback_models = [ai_client.resolve_gemini_model(m) for m in GEMINI_FALLBACK_MODELS]

        reply_text = ""
        for _round in range(_MAX_EMAIL_TOOL_ROUNDS):
            gen = await ai_client.chat_stream(
                model=primary_model, messages=messages, fallback_models=fallback_models,
                tools=_EMAIL_AGENT_TOOLS, max_tokens=1024, temperature=0.2,
                bot_id=bot_id, call_type="meeting_email_reply",
            )
            tool_calls = gen["tool_calls"]
            if not tool_calls:
                reply_text = gen["text"] or ""
                break

            messages.append(gen["message"])
            for tc in tool_calls:
                fn_name = tc["function"]["name"]
                try:
                    args = json.loads(tc["function"]["arguments"] or "{}")
                except (json.JSONDecodeError, TypeError):
                    args = {}
                if fn_name == "get_available_slots":
                    result = await _get_available_slots(
                        args, host_user, supabase,
                        context={"bot": bot, "bot_id": bot_id, "visitor_timezone": owner_tz_str},
                    )
                elif fn_name == "confirm_reschedule":
                    try:
                        new_start = _parse_iso(args.get("new_start") or "")
                        new_end = _parse_iso(args.get("new_end") or "")
                        if new_start.tzinfo is None:
                            new_start = new_start.replace(tzinfo=timezone.utc)
                        if new_end.tzinfo is None:
                            new_end = new_end.replace(tzinfo=timezone.utc)
                        result = await reschedule_meeting_core(
                            meeting, new_start, new_end, bot, bot_id, owner_user, supabase,
                            performed_by="visitor_email",
                        )
                    except ValueError:
                        result = {"error": "Invalid new_start/new_end - use ISO 8601 with a timezone offset."}
                elif fn_name == "confirm_cancel":
                    result = await cancel_meeting_core(
                        meeting, bot, bot_id, owner_user, supabase, performed_by="visitor_email",
                    )
                else:
                    result = {"error": f"unknown tool: {fn_name}"}
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": json.dumps({"result": result})})

        if not reply_text.strip():
            reply_text = "Thanks for your message - someone from our team will follow up shortly to confirm."

        reply_to = _meeting_reply_to(meeting_id)
        subject = f"Re: {meeting.get('title') or 'Meeting'}"
        html_body = notify.build_meeting_reply_email_html(
            title=subject,
            reply_text=reply_text.strip(),
        )
        to_email = meeting.get("attendee_email") or inbound_from_email
        await notify.deliver_email(
            supabase=supabase, owner_user=host_user, to=to_email,
            subject=subject, html=html_body, reply_to=reply_to,
        )
        await _log_meeting_message(
            supabase, meeting_id, direction="outbound",
            from_email=notify.RESEND_EMAIL_FROM, subject=subject, body_text=reply_text.strip(),
        )
    except Exception:
        logger.exception("Meeting email auto-reply failed for meeting %s", meeting_id)


async def _list_outlook_events(args: dict, user: dict, supabase) -> dict:
    if g_err := _need_microsoft(user, required_scope="Calendars.ReadWrite"):
        return g_err
    days = max(1, min(int(args.get("days_ahead") or 7), 60))
    now = datetime.now(tz=timezone.utc)
    return {
        "events": await ms.list_outlook_events(
            supabase,
            user,
            calendar_id=args.get("calendar_id"),
            time_min=now - timedelta(hours=2),
            time_max=now + timedelta(days=days),
            limit=int(args.get("limit") or 25),
        )
    }


async def _create_outlook_event(args: dict, user: dict, supabase, context: Optional[dict] = None) -> dict:
    if g_err := _need_microsoft(user, required_scope="Calendars.ReadWrite"):
        return g_err
    tz_override = None
    if context:
        tz_override = context.get("visitor_timezone") or context.get("bot_timezone")
    if not tz_override and args.get("_owner_timezone"):
        tz_override = args.get("_owner_timezone")
    body_desc = args.get("body") or "Scheduled via AI Assistant"
    if args.get("start") and tz_override and "Time:" not in body_desc:
        time_label = _format_invitation_time(args["start"], tz_override)
        if time_label:
            body_desc = f"{body_desc}\n\nTime: {time_label}"
    return await ms.create_outlook_event(
        supabase,
        user,
        subject=args.get("subject") or "",
        start=args.get("start") or "",
        end=args.get("end") or "",
        body=body_desc,
        location=args.get("location"),
        attendees=list(args.get("attendees") or []) or None,
        is_all_day=bool(args.get("is_all_day")),
        calendar_id=args.get("calendar_id"),
        online_meeting=bool(args.get("online_meeting")),
        timezone_override=tz_override,
    )


def _dedupe_doubled(v):
    """Occasionally the model emits a field value as itself repeated twice
    back-to-back with no separator (e.g. "da@g.comda@g.com") - an LLM
    generation artifact, not anything the visitor typed. Collapse it back
    to the single value when the string is cleanly halvable that way."""
    if not isinstance(v, str) or len(v) < 2 or len(v) % 2 != 0:
        return v
    half = len(v) // 2
    return v[:half] if v[:half] == v[half:] else v


async def _create_lead(args: dict, user: dict, supabase) -> dict:
    bot_id = args.get("bot_id")
    if not bot_id:
        return {"error": "bot_id required"}
    session_id = args.get("session_id")
    company = _dedupe_doubled(args.get("company") or args.get("company_name"))
    fields = {
        "name": _dedupe_doubled(args.get("name")),
        "email": _dedupe_doubled(args.get("email")),
        "phone": _dedupe_doubled(args.get("phone")),
        "company": company,
        "job_title": _dedupe_doubled(args.get("job_title")),
        "country": args.get("country"),
        "city": args.get("city"),
        "region": args.get("region"),
        "lat": args.get("lat"),
        "lon": args.get("lon"),
        "industry": args.get("industry"),
        "budget": args.get("budget"),
    }

    standard_keys = [
        "bot_id", "session_id", "name", "email", "phone", "company", "company_name",
        "job_title", "country", "city", "region", "lat", "lon", "industry", "budget",
    ]
    custom_fields = {k: v for k, v in args.items() if k not in standard_keys and v is not None}

    # Dedupe: one lead per widget session. If a lead already exists for this
    # session, MERGE new (non-null) details into it instead of inserting again.
    existing = None
    if session_id:
        try:
            r = await run_db(lambda: supabase.table("chatty_leads").select("*").eq("bot_id", bot_id).eq(
                "session_id", session_id).order("created_at", desc=True).limit(1).execute())
            if r.data:
                existing = r.data[0]
        except Exception:
            logger.exception("lead dedupe lookup failed")

    try:
        if session_id and (fields.get("name") or fields.get("email")):
            try:
                sess_upd: dict[str, Any] = {}
                if fields.get("name"):
                    sess_upd["visitor_name"] = fields["name"]
                if fields.get("email"):
                    sess_upd["visitor_email"] = fields["email"]
                if sess_upd:
                    await run_db(lambda: supabase.table("chatty_sessions").update(sess_upd).eq("bot_id", bot_id).eq("session_id", session_id).execute())
            except Exception:
                pass

        if existing:
            update = {k: v for k, v in fields.items() if v}
            if custom_fields:
                update["custom_fields"] = {**(existing.get("custom_fields") or {}), **custom_fields}
            if update:
                await run_db(lambda: supabase.table("chatty_leads").update(update).eq("id", existing["id"]).execute())
            return {"success": True, "lead_id": existing["id"], "message": "Lead updated"}

        insert_data = {"bot_id": bot_id, "session_id": session_id, **fields, "custom_fields": custom_fields}
        res = await run_db(lambda: supabase.table("chatty_leads").insert(insert_data).execute())
        if res.data:
            lead = res.data[0]
            try:
                await run_db(lambda: supabase.table("chatty_audit_logs").insert({
                    "bot_id": bot_id,
                    "action": "lead_created",
                    "details": f"Captured lead: {fields.get('name')} ({fields.get('email')})",
                    "performed_by": "assistant",
                }).execute())
            except Exception:
                pass
            try:
                bot_res = await run_db(lambda: supabase.table("chatty_bots").select("webhook_url").eq("id", bot_id).execute())
                webhook_url = (bot_res.data or [{}])[0].get("webhook_url")
                if webhook_url:
                    await notify.deliver_webhook(
                        url=webhook_url, event="new_lead", bot_id=bot_id,
                        data={k: v for k, v in {**fields, "custom_fields": custom_fields, "lead_id": lead["id"]}.items() if v},
                    )
            except Exception:
                logger.exception("lead webhook delivery failed")
            try:
                await notify.enqueue_webhook_event(
                    supabase, bot_id=bot_id, event="lead.created", session_id=session_id or "",
                    data={"id": lead["id"], **{k: v for k, v in {**fields, "custom_fields": custom_fields}.items() if v}},
                )
            except Exception:
                logger.exception("lead.created webhook enqueue failed")
            return {"success": True, "lead_id": lead["id"], "message": "Lead registered successfully"}
        return {"error": "Failed to create lead"}
    except Exception as e:
        logger.exception("create_lead failed")
        return {"error": str(e)}


def _normalize_timezone_string(raw_tz: str) -> str:
    """Normalize user-supplied timezone text (e.g. 'tokyo', 'gmt', 'pst') into a canonical IANA timezone name."""
    clean = (raw_tz or "").strip().lower()
    clean = re.sub(r"^(in|at|my timezone is|timezone|tz)\s+", "", clean).strip()

    CITY_ALIAS_MAP = {
        "tokyo": "Asia/Tokyo",
        "japan": "Asia/Tokyo",
        "jst": "Asia/Tokyo",
        "london": "Europe/London",
        "uk": "Europe/London",
        "gmt": "UTC",
        "utc": "UTC",
        "bst": "Europe/London",
        "colombo": "Asia/Colombo",
        "sri lanka": "Asia/Colombo",
        "india": "Asia/Kolkata",
        "ist": "Asia/Kolkata",
        "delhi": "Asia/Kolkata",
        "mumbai": "Asia/Kolkata",
        "new york": "America/New_York",
        "nyc": "America/New_York",
        "est": "America/New_York",
        "edt": "America/New_York",
        "eastern": "America/New_York",
        "chicago": "America/Chicago",
        "cst": "America/Chicago",
        "cdt": "America/Chicago",
        "central": "America/Chicago",
        "denver": "America/Denver",
        "mst": "America/Denver",
        "mdt": "America/Denver",
        "mountain": "America/Denver",
        "los angeles": "America/Los_Angeles",
        "la": "America/Los_Angeles",
        "sf": "America/Los_Angeles",
        "california": "America/Los_Angeles",
        "pst": "America/Los_Angeles",
        "pdt": "America/Los_Angeles",
        "pacific": "America/Los_Angeles",
        "dubai": "Asia/Dubai",
        "uae": "Asia/Dubai",
        "gst": "Asia/Dubai",
        "singapore": "Asia/Singapore",
        "sgt": "Asia/Singapore",
        "hong kong": "Asia/Hong_Kong",
        "hkt": "Asia/Hong_Kong",
        "sydney": "Australia/Sydney",
        "aest": "Australia/Sydney",
        "melbourne": "Australia/Sydney",
        "brisbane": "Australia/Brisbane",
        "auckland": "Pacific/Auckland",
        "nzst": "Pacific/Auckland",
        "new zealand": "Pacific/Auckland",
        "paris": "Europe/Paris",
        "berlin": "Europe/Berlin",
        "cet": "Europe/Paris",
        "cest": "Europe/Paris",
        "madrid": "Europe/Madrid",
        "rome": "Europe/Rome",
        "amsterdam": "Europe/Amsterdam",
        "toronto": "America/Toronto",
        "vancouver": "America/Vancouver",
        "sao paulo": "America/Sao_Paulo",
        "buenos aires": "America/Argentina/Buenos_Aires",
    }

    if clean in CITY_ALIAS_MAP:
        return CITY_ALIAS_MAP[clean]

    try:
        import pytz
        for tz_name in pytz.all_timezones:
            if tz_name.lower() == clean or tz_name.split("/")[-1].lower() == clean:
                return tz_name
    except Exception:
        pass

    return "UTC"


async def _update_visitor_timezone(args: dict, user: dict, supabase, context: Optional[dict] = None) -> dict:
    """Updates visitor active timezone, records in lead record, and realigns booked meetings."""
    raw_tz = str(args.get("timezone") or "").strip()
    norm_tz = _normalize_timezone_string(raw_tz)

    bot_id = (context or {}).get("bot_id") or ""
    session_id = (context or {}).get("session_id") or ""
    visitor_email = (args.get("visitor_email") or "").strip().lower()

    if context is not None:
        context["visitor_timezone"] = norm_tz

    current_time_str = ""
    try:
        import pytz
        now_dt = datetime.now(timezone.utc).astimezone(pytz.timezone(norm_tz))
        hour12 = now_dt.hour % 12 or 12
        ampm = "AM" if now_dt.hour < 12 else "PM"
        current_time_str = f"{hour12}:{now_dt.minute:02d} {ampm} ({now_dt.tzname() or norm_tz})"
    except Exception:
        current_time_str = ""

    lead_id = None
    try:
        if bot_id and (session_id or visitor_email):
            query = supabase.table("chatty_leads").select("id, email, custom_fields").eq("bot_id", bot_id)
            if session_id:
                query = query.eq("session_id", session_id)
            elif visitor_email:
                query = query.eq("email", visitor_email)
            lead_res = await run_db(lambda: query.order("created_at", desc=True).limit(1).execute())
            if lead_res.data:
                lead_row = lead_res.data[0]
                lead_id = lead_row["id"]
                if not visitor_email and lead_row.get("email"):
                    visitor_email = lead_row["email"]
                custom_fields = lead_row.get("custom_fields") or {}
                custom_fields["visitor_timezone"] = norm_tz
                await run_db(lambda: supabase.table("chatty_leads").update({
                    "custom_fields": custom_fields,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }).eq("id", lead_id).execute())
    except Exception:
        logger.exception("Failed to update visitor timezone in chatty_leads")

    active_meeting = None
    if bot_id and lead_id:
        try:
            now_iso = datetime.now(timezone.utc).isoformat()
            # Security: NEVER look up active meetings by unverified attendee_email.
            # Only query meetings linked to this session's verified lead_id.
            meet_res = await run_db(lambda: supabase.table("chatty_meetings")
                .select("id, bot_id, attendee_name, attendee_email, start_time, end_time, title, status, meeting_link, assigned_to_email, timezone")
                .eq("bot_id", bot_id)
                .eq("lead_id", lead_id)
                .eq("status", "scheduled")
                .gte("end_time", now_iso)
                .order("start_time", desc=False)
                .limit(1)
                .execute())

            if meet_res and meet_res.data:
                m = meet_res.data[0]
                old_tz = m.get("timezone") or (context or {}).get("bot_timezone") or "UTC"
                start_iso = m["start_time"]
                old_formatted = _format_invitation_time(start_iso, old_tz)
                new_formatted = _format_invitation_time(start_iso, norm_tz)

                import pytz
                dt_new = _parse_iso(start_iso)
                if dt_new.tzinfo is None:
                    dt_new = pytz.timezone(old_tz).localize(dt_new)
                dt_new_local = dt_new.astimezone(pytz.timezone(norm_tz))
                is_unusual_hour = dt_new_local.hour < 8 or dt_new_local.hour >= 20

                active_meeting = {
                    "meeting_id": m["id"],
                    "summary": m.get("title") or "Scheduled Appointment",
                    "meeting_link": m.get("meeting_link"),
                    "original_timezone": old_tz,
                    "original_time": old_formatted,
                    "new_timezone": norm_tz,
                    "time_in_new_timezone": new_formatted,
                    "is_unusual_hour": is_unusual_hour,
                }
        except Exception:
            logger.exception("Failed to check active meetings on timezone update")

    if active_meeting:
        return {
            "success": True,
            "timezone": norm_tz,
            "current_local_time": current_time_str,
            "has_booked_meeting": True,
            "active_meeting": active_meeting,
            "instruction": (
                f"Inform the visitor their active timezone has been updated to {norm_tz}"
                + (f" (current local time: {current_time_str}). " if current_time_str else ". ")
                + f"Notify them that their upcoming meeting '{active_meeting['summary']}' was originally scheduled at "
                f"{active_meeting['original_time']}, which translates to {active_meeting['time_in_new_timezone']} in their new timezone. "
                + (f"Note that {active_meeting['time_in_new_timezone']} may be outside regular daytime hours. " if active_meeting['is_unusual_hour'] else "")
                + f"Ask the visitor: 'Would you like to keep this scheduled time ({active_meeting['time_in_new_timezone']}), "
                f"or would you like to reschedule it to a convenient daytime slot in your new {norm_tz} timezone?' "
                f"If they want to reschedule, use `get_available_slots` to offer fresh slots in {norm_tz}."
            ),
        }

    return {
        "success": True,
        "timezone": norm_tz,
        "current_local_time": current_time_str,
        "has_booked_meeting": False,
        "message": f"Timezone successfully updated to {norm_tz}. All meeting slots and availability will now be presented in {norm_tz}.",
    }


async def _process_widget_booking(args: dict, user: dict, supabase, result: dict, context: dict):
    audit_repository = SupabaseAuditLogRepository(supabase)
    await booking_service.process_widget_booking(
        args,
        user,
        supabase,
        result,
        context,
        run_db=run_db,
        dedupe_doubled=_dedupe_doubled,
        parse_iso=_parse_iso,
        format_invitation_time=_format_invitation_time,
        meeting_reply_to=_meeting_reply_to,
        log_meeting_message=_log_meeting_message,
        audit_append=audit_repository.append,
    )


# ---------------------------------------------------------------------------
# Web search - via Jina AI (s.jina.ai). Self-contained here rather than
# importing plugins.widget_brain's own _web_search (used by the tool-calling
# loop) or main.py's _fetch_url_content (used by the widget's KB crawler) -
# main.py imports this module, so pulling from either would be circular.
# ---------------------------------------------------------------------------


async def _web_search(args: dict, user: dict, supabase) -> dict:
    query = (args.get("query") or "").strip()
    if not query:
        return {"error": "query is required"}
    key = os.environ.get("JINA_API_KEY", "").strip()
    headers = {"Accept": "text/plain", "X-Respond-With": "no-content"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(f"https://s.jina.ai/{urllib.parse.quote(query)}", headers=headers)
            if r.status_code == 200 and r.text.strip():
                return {"results": r.text.strip()[:6000]}
            if r.status_code in (401, 402, 403):
                logger.warning("web_search auth error %s - check JINA_API_KEY", r.status_code)
    except Exception:
        logger.exception("web_search failed for %r", query)
    return {"error": "Web search is unavailable right now."}


async def _create_payment_checkout(
    args: dict[str, Any],
    user: dict[str, Any],
    supabase,
    *,
    context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Autonomously generate a payment checkout session for a visitor in chat and record the pending order in chatty_orders."""
    import uuid as _uuid
    from app.core.crypto import decrypt_secret
    from app.services.booking.payment_gateways import PaymentGatewaysService

    ctx = context or {}
    bot_id = str(ctx.get("bot_id") or (ctx.get("bot") or {}).get("id") or "").strip()
    session_id = str(ctx.get("session_id") or "").strip()
    if not bot_id:
        return {"error": "Bot ID is missing from conversation context."}

    title = str(args.get("title") or "Order Payment").strip()[:250]
    currency = str(args.get("currency") or "USD").strip().lower()[:5] or "usd"
    product_id = str(args.get("product_id") or "").strip()
    sku = str(args.get("sku") or "").strip()
    raw_dollars = args.get("amount_dollars")
    raw_cents = args.get("amount_cents")
    amount_cents = 0
    try:
        if raw_dollars is not None:
            amount_cents = int(round(float(raw_dollars) * 100))
        elif raw_cents is not None:
            amount_cents = int(raw_cents)
    except Exception:
        amount_cents = 0

    # 1. Load active payment integrations for this bot
    res = await run_db(
        lambda: supabase.table("chatty_payment_integrations")
        .select("*")
        .eq("bot_id", bot_id)
        .eq("is_active", True)
        .execute()
    )
    rows = res.data if (res and res.data) else []
    if not rows:
        return {
            "error": (
                "No active payment gateway is connected for this chatbot yet. "
                "Politely ask the visitor for their email address so our team can send them an invoice."
            )
        }

    integration = rows[0]
    if not all(r.get("ai_payment_allowed", True) for r in rows):
        return {
            "ai_restricted": True,
            "message": (
                "Autonomous payment checkout is restricted by business policy. "
                "Collect the visitor's name and email address and let them know a human team member will dispatch a secure checkout link shortly."
            ),
        }

    # 1b. Authoritative Catalog Price Resolution (prevents prompt-injection price tampering)
    catalog_product: Optional[dict[str, Any]] = None
    try:
        if product_id:
            cat_res = await run_db(
                lambda: supabase.table("chatty_media_items")
                .select("id, title, sku, price, currency, metadata")
                .eq("bot_id", bot_id)
                .eq("id", product_id)
                .limit(1)
                .execute()
            )
            if cat_res and cat_res.data:
                catalog_product = cat_res.data[0]
            else:
                wc_res = await run_db(
                    lambda: supabase.table("chatty_media_items")
                    .select("id, title, sku, price, currency, metadata")
                    .eq("bot_id", bot_id)
                    .contains("metadata", {"woocommerce_id": int(product_id) if product_id.isdigit() else product_id})
                    .limit(1)
                    .execute()
                )
                if wc_res and wc_res.data:
                    catalog_product = wc_res.data[0]
        if not catalog_product and sku:
            sku_res = await run_db(
                lambda: supabase.table("chatty_media_items")
                .select("id, title, sku, price, currency, metadata")
                .eq("bot_id", bot_id)
                .eq("sku", sku)
                .limit(1)
                .execute()
            )
            if sku_res and sku_res.data:
                catalog_product = sku_res.data[0]
        if not catalog_product and title and not product_id and not sku:
            def _query_by_title():
                q = (
                    supabase.table("chatty_media_items")
                    .select("id, title, sku, price, currency, metadata")
                    .eq("bot_id", bot_id)
                )
                q = q.ilike("title", title) if hasattr(q, "ilike") else q.eq("title", title)
                return q.limit(1).execute()

            title_res = await run_db(_query_by_title)
            if title_res and title_res.data:
                catalog_product = title_res.data[0]
    except Exception:
        logger.warning("Catalog price lookup failed during checkout", exc_info=True)

    bot_cfg = ctx.get("bot") if isinstance(ctx.get("bot"), dict) else {}
    extra = integration.get("extra_config") or {}
    allow_custom_amount = bool(
        bot_cfg.get("allow_custom_checkout_amount")
        or extra.get("allow_custom_checkout_amount")
    )

    if catalog_product is not None:
        raw_cat_price = catalog_product.get("price")
        try:
            cat_cents = int(round(float(raw_cat_price) * 100)) if raw_cat_price is not None else 0
        except (TypeError, ValueError):
            cat_cents = 0
        if cat_cents < 50:
            return {"error": "This catalog product does not have a valid checkout price configured."}
        # Always enforce authoritative catalog price, currency, and title (ignore LLM-supplied price)
        amount_cents = cat_cents
        if catalog_product.get("currency"):
            currency = str(catalog_product["currency"]).strip().lower()[:5] or currency
        if catalog_product.get("title"):
            title = str(catalog_product["title"]).strip()[:250]
    elif product_id or sku:
        return {
            "error": (
                "The requested product could not be verified in this store's catalog. "
                "Do NOT invent a price; verify the product with the catalog or ask a human agent to assist."
            )
        }
    elif not allow_custom_amount:
        return {
            "custom_amount_blocked": True,
            "error": (
                "Autonomous custom-amount checkout is disabled for security. "
                "Only verified catalog products (with `product_id` or `sku`) can be checked out autonomously. "
                "Collect the customer's email so a human team member can send a custom checkout link."
            ),
        }

    if amount_cents < 50:
        return {"error": "Amount must be at least $0.50 (50 cents) to create a checkout session."}

    max_cents = None
    for r in rows:
        if r.get("ai_max_amount_cents"):
            max_cents = int(r["ai_max_amount_cents"])
            break

    if max_cents and amount_cents > max_cents:
        max_fmt = f"${(max_cents / 100):,.2f}"
        req_fmt = f"${(amount_cents / 100):,.2f}"
        return {
            "amount_exceeds_cap": True,
            "message": (
                f"The requested amount ({req_fmt}) exceeds the autonomous AI checkout cap ({max_fmt}). "
                f"Do NOT generate a checkout link; invite the visitor to book a call or share their email so our sales team can send a custom quote."
            ),
        }

    prov = str(integration.get("provider") or "stripe").lower().strip()
    secret = decrypt_secret(integration.get("secret_key_encrypted") or "")

    # 2. Hydrate customer details from args, chatty_leads, and chatty_sessions
    customer_email = str(args.get("customer_email") or "").strip() or None
    customer_name = str(args.get("customer_name") or "").strip() or None
    customer_phone: Optional[str] = None
    customer_country: Optional[str] = None
    channel = "web"

    if session_id:
        if session_id.startswith("wa:"): channel = "whatsapp"
        elif session_id.startswith("tg:"): channel = "telegram"
        elif session_id.startswith("ig:"): channel = "instagram"
        elif session_id.startswith("fb:"): channel = "messenger"
        elif session_id.startswith("sms:"): channel = "sms"
        elif session_id.startswith("tt:"): channel = "tiktok"

        try:
            lead_res = await run_db(
                lambda: supabase.table("chatty_leads")
                .select("name, email, phone, country")
                .eq("bot_id", bot_id)
                .eq("session_id", session_id)
                .limit(1)
                .execute()
            )
            if lead_res and lead_res.data:
                lrow = lead_res.data[0]
                customer_name = customer_name or lrow.get("name")
                customer_email = customer_email or lrow.get("email")
                customer_phone = lrow.get("phone")
                customer_country = lrow.get("country")
        except Exception:
            pass

    order_id = str(_uuid.uuid4())
    backend_base = os.environ.get("CHATTY_BACKEND_URL", "https://api.chatty.personaliai.com").rstrip("/")
    success_url = f"{backend_base}/api/bots/{bot_id}/payments/return?status=success&order_id={order_id}&provider={prov}"
    cancel_url = f"{backend_base}/api/bots/{bot_id}/payments/return?status=cancel&order_id={order_id}&provider={prov}"

    metadata = {
        "order_id": order_id,
        "bot_id": bot_id,
        "session_id": session_id,
        "caller": "ai",
        "sent_by": "ai_agent",
        "customer_name": customer_name or "",
        "customer_email": customer_email or "",
        "channel": channel,
    }

    try:
        if prov == "stripe":
            checkout_res = await PaymentGatewaysService.create_stripe_checkout(
                secret_key=secret,
                amount_cents=amount_cents,
                currency=currency,
                title=title,
                customer_email=customer_email,
                success_url=success_url,
                cancel_url=cancel_url,
                metadata=metadata,
            )
        elif prov == "polar":
            checkout_res = await PaymentGatewaysService.create_polar_checkout(
                access_token=secret,
                organization_id=extra.get("organization_id") or "",
                amount_cents=amount_cents,
                currency=currency,
                title=title,
                customer_email=customer_email,
                success_url=success_url,
                metadata=metadata,
            )
        elif prov == "lemonsqueezy":
            variant_id = await PaymentGatewaysService.resolve_lemonsqueezy_variant(
                secret, extra.get("store_id"), None
            )
            checkout_res = await PaymentGatewaysService.create_lemonsqueezy_checkout(
                variant_id=variant_id,
                api_key=secret,
                store_id=extra.get("store_id") or "",
                amount_cents=amount_cents,
                currency=currency,
                title=title,
                customer_email=customer_email,
                success_url=success_url,
                metadata=metadata,
            )
        elif prov == "paypal":
            checkout_res = await PaymentGatewaysService.create_paypal_checkout(
                client_id=integration.get("publishable_key") or "",
                client_secret=secret,
                test_mode=bool(integration.get("test_mode", True)),
                amount_cents=amount_cents,
                currency=currency,
                title=title,
                customer_email=customer_email,
                success_url=success_url,
                cancel_url=cancel_url,
                metadata=metadata,
            )
        else:
            return {"error": f"Unsupported payment gateway provider: {prov}"}
    except Exception as exc:
        logger.warning("AI autonomous checkout creation failed for %s: %s", prov, exc)
        return {"error": f"Could not generate checkout link: {exc}"}

    checkout_url = checkout_res["checkout_url"]
    gw_id = checkout_res.get("session_id") or checkout_res.get("order_id") or ""

    order_record = {
        "id": order_id,
        "bot_id": bot_id,
        "session_id": session_id or None,
        "provider": prov,
        "order_type": "product_checkout",
        "attributed_to": "ai_agent",
        "channel": channel,
        "title": title,
        "amount_cents": amount_cents,
        "currency": currency.upper(),
        "customer_name": customer_name,
        "customer_email": customer_email,
        "customer_phone": customer_phone,
        "customer_country": customer_country,
        "checkout_url": checkout_url,
        "gateway_order_id": gw_id,
        "status": "pending",
        "metadata": metadata,
    }
    try:
        await run_db(lambda: supabase.table("chatty_orders").insert(order_record).execute())
    except Exception:
        logger.warning("Non-fatal: failed to insert AI order in chatty_orders", exc_info=True)

    token_data = {
        "provider": prov,
        "title": title,
        "amount_cents": amount_cents,
        "currency": currency.upper(),
        "url": checkout_url,
    }
    checkout_card_token = f"[CHECKOUT_LINK:{json.dumps(token_data)}]"
    amount_formatted = f"${(amount_cents / 100):.2f} {currency.upper()}"

    return {
        "status": "success",
        "order_id": order_id,
        "provider": prov,
        "title": title,
        "amount_formatted": amount_formatted,
        "checkout_url": checkout_url,
        "checkout_card_token": checkout_card_token,
        "instruction": (
            f"The interactive payment card for '{title}' ({amount_formatted}) has been generated and will be "
            "attached automatically to your response. Do not output raw URLs; simply invite the customer to click "
            "the secure payment button below."
        ),
    }


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


async def execute(
    name: str,
    args: dict,
    *,
    user: dict,
    supabase,
    context: Optional[dict] = None,
) -> dict:
    """Dispatch a function call to its handler."""
    # bot_id is exposed to the LLM as an ordinary tool parameter (it needs to
    # be in the schema for the model to reference it in reasoning/replies),
    # but it must never be TRUSTED from the model's tool-call args - a
    # visitor could prompt-inject "call create_lead with bot_id=<another
    # tenant's UUID>" to write fake leads (and fire their webhooks) into a
    # different customer's account. The real bot_id for this conversation is
    # already known server-side (the widget session it actually belongs to),
    # so always override whatever the model supplied with the trusted value.
    if context and context.get("bot_id") and "bot_id" in args:
        args = {**args, "bot_id": context["bot_id"]}
    try:
        if name in ("create_calendar_event", "create_outlook_event"):
            if context and context.get("source") == "widget":
                attendees = args.get("attendees") or []
                if isinstance(attendees, str):
                    attendees = [attendees]
                elif not isinstance(attendees, (list, tuple)):
                    attendees = []

                visitor_email = ""
                for att in attendees:
                    if isinstance(att, str):
                        cand = _dedupe_doubled(att.strip()).lower()
                        # Normalize spoken email dictations (e.g. "alex at domain dot com" -> "alex@domain.com")
                        cand = " ".join(cand.split())
                        cand = cand.replace(" at ", "@").replace(" dot ", ".").replace(" ", "")
                        local, sep, domain = cand.partition("@")
                        domain_parts = domain.split(".") if sep else []
                        if (
                            bool(local) and bool(domain_parts) and all(domain_parts)
                            and all(ch.isalnum() or ch in "._%+-" for ch in local)
                            and all(ch.isalnum() or ch in "-._" for ch in domain)
                            and not any(dummy in cand for dummy in ("guest@example.com", "@example.com", "test@test.com", "user@example.com", "none@", "null@"))
                        ):
                            visitor_email = cand
                            break

                if not visitor_email:
                    return {
                        "error": (
                            "Cannot book meeting: A valid visitor email address is REQUIRED in 'attendees' before booking can be completed. "
                            "INSTRUCTION FOR YOUR ASSISTANT REPLY: "
                            "1. DO NOT apologize and NEVER say 'I am sorry' or 'Unfortunately'! There is no error to apologize for. "
                            "2. Enthusiastically confirm allocating the chosen slot (e.g. 'Great! [Selected Time] is reserved for you.'). "
                            "3. In the exact same message, ask the visitor for their full name and email address, and invite optional details (phone number, company name) to complete the reservation and send the calendar invite. "
                            "4. STOP and wait for the visitor to reply with their contact details before calling this tool again."
                        )
                    }

                # Ensure args['attendees'] has the clean visitor email
                args = {**args, "attendees": [visitor_email]}

                bot_cfg = (context or {}).get("bot") or {}

                # Require visitor full name before booking
                raw_vname = str(args.get("visitor_name") or args.get("name") or "").strip()
                summary = args.get("summary") or args.get("subject") or ""
                clean_name = raw_vname or summary.replace("Demo Meeting with ", "").replace("Demo Meeting with", "").replace("Demo Meeting", "").strip()
                invalid_names = {"guest", "visitor", "user", "attendee", "none", "null", "ues", "uesues", "yes"}

                if clean_name and clean_name.lower() not in invalid_names and "@" not in clean_name:
                    args["visitor_name"] = clean_name
                    if not summary or summary.strip().lower() in ("demo meeting", "meeting", "consultation", "demo meeting with"):
                        target_summary = f"Demo Meeting with {clean_name}"
                        if "subject" in args:
                            args["subject"] = target_summary
                        else:
                            args["summary"] = target_summary
                else:
                    session_id = context.get("session_id")
                    bot_id = context.get("bot_id")
                    has_db_name = False
                    if session_id and bot_id:
                        try:
                            lead_res = await run_db(lambda: supabase.table("chatty_leads").select("name").eq("bot_id", bot_id).eq("session_id", session_id).order("created_at", desc=True).limit(1).execute())
                            if lead_res.data and lead_res.data[0].get("name"):
                                db_n = lead_res.data[0]["name"].strip()
                                if db_n and db_n.lower() not in invalid_names:
                                    has_db_name = True
                                    clean_name = db_n
                                    args["visitor_name"] = clean_name
                                    if not summary or summary.strip().lower() in ("demo meeting", "meeting", "consultation", "demo meeting with"):
                                        target_summary = f"Demo Meeting with {clean_name}"
                                        if "subject" in args:
                                            args["subject"] = target_summary
                                        else:
                                            args["summary"] = target_summary
                        except Exception:
                            pass
                    if not has_db_name:
                        return {
                            "error": (
                                "Cannot book meeting: Visitor's name is REQUIRED before booking. "
                                "INSTRUCTION FOR YOUR ASSISTANT REPLY: "
                                "DO NOT apologize and NEVER say 'I am sorry'. "
                                "Politely ask the visitor for their full name so their calendar invite can be addressed properly."
                            )
                        }

                # Defense 1: Block Disposable Email Providers
                if bot_cfg.get("booking_block_disposable_emails"):
                    email_domain = visitor_email.split("@")[-1].lower() if "@" in visitor_email else ""
                    if email_domain in DISPOSABLE_EMAIL_DOMAINS:
                        return {
                            "error": (
                                f"Cannot book meeting: The email address domain '@{email_domain}' is a temporary or disposable email service. "
                                "Do NOT call this tool yet. Inform the visitor that temporary or disposable email addresses are not accepted, "
                                "and ask them to provide a permanent, valid email address to complete their booking."
                            )
                        }

                # Defense 2: Require Business / Work Email
                if bot_cfg.get("booking_require_business_email"):
                    email_domain = visitor_email.split("@")[-1].lower() if "@" in visitor_email else ""
                    if email_domain in CONSUMER_EMAIL_DOMAINS:
                        return {
                            "error": (
                                f"Cannot book meeting: Personal email addresses (@{email_domain}) are not accepted. "
                                "Do NOT call this tool yet. Ask the visitor to provide their company or business work email address "
                                "(e.g. name@company.com) to schedule this appointment."
                            )
                        }

                # Defense 3: Limit 1 Active Booking Per Attendee Email
                if bot_cfg.get("booking_limit_one_active"):
                    bot_id_val = context.get("bot_id") or bot_cfg.get("id")
                    if bot_id_val and visitor_email:
                        try:
                            now_iso = datetime.now(timezone.utc).isoformat()
                            existing_meetings = await run_db(
                                lambda: supabase.table("chatty_meetings")
                                .select("id, start_time, end_time, title")
                                .eq("bot_id", bot_id_val)
                                .eq("attendee_email", visitor_email)
                                .eq("status", "scheduled")
                                .gte("end_time", now_iso)
                                .limit(1)
                                .execute()
                            )
                            if existing_meetings.data:
                                return {
                                    "error": (
                                        f"Cannot book meeting: An upcoming meeting is already scheduled for {visitor_email}. "
                                        "Visitors are limited to 1 active scheduled meeting at a time. "
                                        "Do NOT call this tool. Inform the visitor that they already have an active appointment, "
                                        "and offer to help them reschedule or cancel their existing meeting instead."
                                    )
                                }
                        except Exception:
                            logger.exception("Active meeting check failed; failing open")

                # Defense 4: Email OTP Verification
                if bot_cfg.get("booking_email_verification"):
                    bot_id_val = context.get("bot_id") or bot_cfg.get("id") or "default"
                    sess_id_val = context.get("session_id") or "default"
                    otp_state = await _get_booking_otp_state(bot_id_val, sess_id_val, visitor_email)

                    is_verified = bool(otp_state and otp_state.get("verified"))
                    if not is_verified:
                        supplied_code = str(args.get("verification_code") or "").strip()
                        if supplied_code and otp_state:
                            # Check lockout BEFORE comparing code to stop brute-force after 5 failures
                            if int(otp_state.get("attempts") or 0) >= _OTP_MAX_ATTEMPTS:
                                await _delete_booking_otp(bot_id_val, sess_id_val, visitor_email)
                                return {
                                    "error": (
                                        "Too many incorrect verification attempts. The verification code has expired. "
                                        "Please ask the visitor if they would like a new verification code sent to their email."
                                    )
                                }
                            expected_code = str(otp_state.get("code") or "").strip()
                            if expected_code and hmac.compare_digest(supplied_code, expected_code):
                                # Single-use: purge OTP immediately upon successful verification
                                await _delete_booking_otp(bot_id_val, sess_id_val, visitor_email)
                            else:
                                attempts = await _increment_booking_otp_attempts(bot_id_val, sess_id_val, visitor_email)
                                if attempts >= _OTP_MAX_ATTEMPTS:
                                    await _delete_booking_otp(bot_id_val, sess_id_val, visitor_email)
                                    return {
                                        "error": (
                                            "Too many incorrect verification attempts. The verification code has expired. "
                                            "Please ask the visitor if they would like a new verification code sent to their email."
                                        )
                                    }
                                return {
                                    "error": (
                                        f"The verification code '{supplied_code}' is incorrect. "
                                        f"Do NOT complete the booking yet. Ask the visitor to check the 6-digit verification code "
                                        f"sent to {visitor_email} and provide the correct code."
                                    )
                                }
                        else:
                            # Code not supplied or OTP not sent yet: generate and dispatch OTP
                            code = f"{secrets.randbelow(900000) + 100000}"
                            await _save_booking_otp(bot_id_val, sess_id_val, visitor_email, code, ttl_seconds=600)
                            bot_name = bot_cfg.get("name") or "Chatty Assistant"
                            try:
                                await notify.send_booking_otp_email(
                                    to=visitor_email,
                                    code=code,
                                    bot_name=bot_name,
                                    supabase=supabase,
                                    owner_user=user,
                                )
                            except Exception:
                                logger.exception("Failed to send booking OTP email")

                            return {
                                "error": (
                                    f"A 6-digit verification code has been sent to {visitor_email}. "
                                    "Do NOT confirm or book the meeting yet! "
                                    f"Inform the visitor that a 6-digit verification code was just emailed to {visitor_email}, "
                                    "and ask them to reply with the code to confirm their appointment."
                                ),
                                "otp_sent": True,
                                "email": visitor_email,
                            }

            if context and context.get("bot_id") and context.get("bot") and args.get("start"):
                try:
                    start_dt = _parse_iso(args["start"])
                    quota_err = await check_bot_meeting_quota(context["bot_id"], start_dt, context["bot"], supabase)
                    if quota_err:
                        return {"error": quota_err["message"]}
                except Exception:
                    pass

            # Assignment + hard conflict guard, combined: neither
            # create_calendar_event nor create_outlook_event did any
            # freeBusy check of their own before this - they trusted the
            # model to have called an availability check first and gotten it
            # right. A model that skipped the check (or hallucinated a slot)
            # could double-book. pick_assignee re-checks fresh, right here,
            # which of the bot's bookable members (owner + any round-robin
            # teammates) are actually free for this exact slot; if nobody is,
            # that itself is the conflict guard. The chosen member's own
            # tokens (not necessarily the owner's) are used to create the
            # event below, and their email is threaded through to
            # _process_widget_booking for the chatty_meetings row.
            booking_user = user
            if context and context.get("bot") and args.get("start") and args.get("end"):
                try:
                    from plugins import availability_engine as avail
                    bot_cfg = context["bot"]
                    bot_id_for_assign = context.get("bot_id") or bot_cfg.get("id")
                    owner_tz_str = avail.resolve_owner_timezone(bot_cfg, user)
                    visitor_tz_str = (context or {}).get("visitor_timezone") or owner_tz_str
                    start_dt = _parse_iso(args["start"])
                    end_dt = _parse_iso(args["end"])
                    if start_dt.tzinfo is None:
                        try:
                            start_dt = pytz.timezone(visitor_tz_str).localize(start_dt)
                        except Exception:
                            start_dt = start_dt.replace(tzinfo=timezone.utc)
                    if end_dt.tzinfo is None:
                        try:
                            end_dt = pytz.timezone(visitor_tz_str).localize(end_dt)
                        except Exception:
                            end_dt = end_dt.replace(tzinfo=timezone.utc)

                    slot_start_utc = start_dt.astimezone(timezone.utc)
                    slot_end_utc = end_dt.astimezone(timezone.utc)

                    buffer_minutes = int(bot_cfg.get("buffer_minutes") or 0)
                    members = await avail.get_bookable_members(supabase, bot_id_for_assign, bot_cfg, user)
                    assignee = await avail.pick_assignee(
                        supabase, bot_id=bot_id_for_assign, members=members, owner_tz_str=owner_tz_str,
                        buffer_minutes=buffer_minutes,
                        slot_start_utc=slot_start_utc, slot_end_utc=slot_end_utc,
                        bot=bot_cfg,
                    )
                    if assignee is None:
                        return {
                            "error": (
                                "That slot is no longer available for any bookable team member - it may be "
                                "outside their schedule, conflict with an existing booking, or violate the "
                                "required buffer. Call get_available_slots to find a real open time and "
                                "offer that to the visitor instead."
                            )
                        }
                    booking_user = assignee["user"]
                    if assignee.get("table"):
                        booking_user["_table"] = assignee["table"]
                    if assignee.get("calendar_id"):
                        args = {**args, "calendar_id": assignee["calendar_id"]}
                    args = {
                        **args,
                        "_assigned_to_email": assignee["email"],
                        "_assigned_to_name": assignee.get("name") or assignee["email"],
                    }
                except (g.GoogleNotConnected, ms.MicrosoftNotConnected):
                    raise
                except Exception:
                    # Fail open, same posture as the quota check above - a
                    # broken conflict check shouldn't itself block every
                    # booking; it just means this particular safety net
                    # didn't fire for this call.
                    logger.exception("Booking conflict guard failed")

        if name == "create_calendar_event":
            res = await _create_calendar_event(args, booking_user, supabase, context=context)
            if context and context.get("source") == "widget" and "error" not in res:
                await _process_widget_booking(args, booking_user, supabase, res, context)
            if args.get("_assigned_to_email") and isinstance(res, dict):
                res["assigned_to_email"] = args["_assigned_to_email"]
            return res
        if name == "check_calendar_availability":
            return await _check_calendar_availability(args, user, supabase, context=context)
        if name == "get_available_slots":
            return await _get_available_slots(args, user, supabase, context=context)
        if name == "reschedule_meeting":
            return await _reschedule_meeting(args, user, supabase, context=context)
        if name == "cancel_meeting":
            return await _cancel_meeting(args, user, supabase, context=context)
        if name == "create_lead":
            return await _create_lead(args, user, supabase)
        if name == "update_visitor_timezone":
            return await _update_visitor_timezone(args, user, supabase, context=context)
        if name == "lookup_woocommerce_order":
            from app.services import woocommerce_service
            bot_id_val = (context or {}).get("bot_id") or args.get("bot_id") or ((context or {}).get("bot") or {}).get("id")
            if not bot_id_val:
                return {"error": "Bot ID is missing from context."}
            order_num = str(args.get("order_number") or "").strip()
            v_email = str(args.get("email") or "").strip() or None
            v_phone = str(args.get("phone") or "").strip() or None
            sess_id = (context or {}).get("session_id") or ""
            # If WhatsApp session and no phone provided, auto-fill from wa:<phone>
            if not v_phone and sess_id.startswith("wa:"):
                v_phone = sess_id[3:].strip()
            res = await woocommerce_service.lookup_order(
                str(bot_id_val),
                order_num,
                email=v_email,
                phone=v_phone,
            )
            if isinstance(res, dict) and res.get("requires_human_review") and sess_id and supabase:
                try:
                    edge_flags = []
                    if res.get("is_split_shipment"):
                        edge_flags.append("Split shipment")
                    if res.get("is_partial_refund"):
                        edge_flags.append("Partial refund")
                    reason_str = f"Order #{res.get('order_number') or order_num}: {', '.join(edge_flags) or 'Edge-case review'}"
                    await run_db(
                        lambda: supabase.table("chatty_sessions").update({
                            "needs_attention": True,
                            "escalation_reason": reason_str[:200],
                            "priority": "high",
                        }).eq("bot_id", str(bot_id_val)).eq("session_id", sess_id).execute()
                    )
                except Exception:
                    logger.warning("Failed to flag session for order edge-case human review", exc_info=True)
            return res
        if name == "search_woocommerce_products":
            from app.services import woocommerce_service
            bot_id_val = (context or {}).get("bot_id") or args.get("bot_id") or ((context or {}).get("bot") or {}).get("id")
            if not bot_id_val:
                return {"error": "Bot ID is missing from context."}
            min_p = float(args["min_price"]) if args.get("min_price") not in (None, "") else None
            max_p = float(args["max_price"]) if args.get("max_price") not in (None, "") else None
            on_sale_val = bool(args["on_sale"]) if args.get("on_sale") is not None else None
            featured_val = bool(args["featured"]) if args.get("featured") is not None else None
            in_stock_val = bool(args.get("in_stock_only", True))
            limit_val = int(args.get("limit") or 5)
            return await woocommerce_service.search_products_live(
                str(bot_id_val),
                query=str(args.get("query") or "").strip() or None,
                product_id=str(args.get("product_id") or "").strip() or None,
                sku=str(args.get("sku") or "").strip() or None,
                category=str(args.get("category") or "").strip() or None,
                tag=str(args.get("tag") or "").strip() or None,
                min_price=min_p,
                max_price=max_p,
                on_sale=on_sale_val,
                featured=featured_val,
                in_stock_only=in_stock_val,
                attribute_filter=str(args.get("attribute_filter") or "").strip() or None,
                sort_by=str(args.get("sort_by") or "relevance").strip(),
                limit=limit_val,
            )
        if name == "get_woocommerce_store_info":
            from app.services import woocommerce_service
            bot_id_val = (context or {}).get("bot_id") or args.get("bot_id") or ((context or {}).get("bot") or {}).get("id")
            if not bot_id_val:
                return {"error": "Bot ID is missing from context."}
            return await woocommerce_service.get_store_info_live(
                str(bot_id_val),
                info_type=str(args.get("info_type") or "categories").strip(),
                coupon_code=str(args.get("coupon_code") or "").strip() or None,
                coupon_id=str(args.get("coupon_id") or "").strip() or None,
                product_id=str(args.get("product_id") or "").strip() or None,
                product_name=str(args.get("product_name") or "").strip() or None,
                variation_id=str(args.get("variation_id") or "").strip() or None,
                category_id=str(args.get("category_id") or "").strip() or None,
                tag_id=str(args.get("tag_id") or "").strip() or None,
                attribute_id=str(args.get("attribute_id") or "").strip() or None,
                term_id=str(args.get("term_id") or "").strip() or None,
                review_id=str(args.get("review_id") or "").strip() or None,
                zone_id=str(args.get("zone_id") or "").strip() or None,
                gateway_id=str(args.get("gateway_id") or "").strip() or None,
            )
        if name == "lookup_woocommerce_customer":
            from app.services import woocommerce_service
            bot_id_val = (context or {}).get("bot_id") or args.get("bot_id") or ((context or {}).get("bot") or {}).get("id")
            if not bot_id_val:
                return {"error": "Bot ID is missing from context."}
            v_email = str(args.get("email") or "").strip() or None
            v_phone = str(args.get("phone") or "").strip() or None
            sess_id = (context or {}).get("session_id") or ""
            if not v_phone and sess_id.startswith("wa:"):
                v_phone = sess_id[3:].strip()
            return await woocommerce_service.lookup_customer_profile(
                str(bot_id_val),
                customer_id=str(args.get("customer_id") or "").strip() or None,
                email=v_email,
                phone=v_phone,
            )
        if name == "create_payment_checkout":
            return await _create_payment_checkout(args, user, supabase, context=context)
        if name == "web_search":
            return await _web_search(args, user, supabase)
        if name == "list_outlook_events":
            return await _list_outlook_events(args, user, supabase)
        if name == "create_outlook_event":
            res = await _create_outlook_event(args, booking_user, supabase, context=context)
            if context and context.get("source") == "widget" and "error" not in res:
                await _process_widget_booking(args, booking_user, supabase, res, context)
            if args.get("_assigned_to_email") and isinstance(res, dict):
                res["assigned_to_email"] = args["_assigned_to_email"]
            return res
        return {"error": f"unknown tool: {name}"}
    except ms.MicrosoftNotConnected:
        return {
            "error": "Microsoft not connected. Ask the user to visit /dashboard/integrations.",
        }
    except g.GoogleNotConnected:
        return {
            "error": "Google not connected. Ask the user to visit /dashboard/integrations to connect their Google account.",
        }
    except Exception as exc:  # noqa: BLE001
        logger.exception("tool %s failed", name)
        return {"error": f"tool failed: {exc}"}
