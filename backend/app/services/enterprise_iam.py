"""Enterprise Multi-Tenant IAM, SSO/SAML/OIDC, SCIM 2.0 & Hash-Chained Audit Service.

Provides:
  * Organization & RBAC membership management (`owner`, `admin`, `billing_admin`, `member`, `viewer`).
  * SAML 2.0 / OIDC SSO configuration with AES-256-GCM encrypted client secrets and SSRF-safe URL validation.
  * SCIM 2.0 (RFC 7643 / RFC 7644) bearer token auth (constant-time SHA-256) and User provisioning/deprovisioning.
  * Tamper-evident cryptographic hash-chained audit trail (`compute_audit_entry_hash`,
    `append_chained_audit_event`, `verify_audit_chain`).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

from fastapi import HTTPException

from app.core import ssrf
from app.core.clients import supabase
from app.core.crypto import encrypt_secret
from app.core.db import run_db

logger = logging.getLogger("chatty.enterprise_iam")

VALID_ORG_ROLES: tuple[str, ...] = ("owner", "admin", "billing_admin", "member", "viewer")
ADMIN_ORG_ROLES = frozenset({"owner", "admin"})
VALID_SSO_PROTOCOLS = frozenset({"saml2", "oidc"})

SCIM_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
SCIM_LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
SCIM_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
SCIM_ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
SCIM_SPC_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"

GENESIS_HASH = "0" * 64

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
_DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_SCIM_FILTER_RE = re.compile(
    r'^\s*(userName|externalId|emails\.value)\s+eq\s+"([^"]+)"\s*$',
    re.IGNORECASE,
)


def normalize_slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", (value or "").strip().lower()).strip("-")
    if not slug or len(slug) < 3 or not _SLUG_RE.match(slug):
        raise HTTPException(
            status_code=400,
            detail="Organization slug must be 3-64 lowercase alphanumeric characters or hyphens.",
        )
    return slug


def normalize_domain(domain: str) -> str:
    cleaned = (domain or "").strip().lower().lstrip("@")
    if "://" in cleaned:
        cleaned = urlparse(cleaned).hostname or ""
    cleaned = cleaned.rstrip(".")
    if not _DOMAIN_RE.match(cleaned):
        raise HTTPException(status_code=400, detail=f"Invalid domain format: {domain!r}")
    return cleaned


def hash_scim_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()


def generate_scim_token() -> tuple[str, str, str]:
    """Return `(raw_token, token_hash, prefix)` for a newly minted SCIM bearer token."""
    raw = f"scim_live_{secrets.token_urlsafe(36)}"
    return raw, hash_scim_token(raw), raw[:16]


async def validate_sso_url(url: Optional[str], field_name: str) -> Optional[str]:
    """Ensure SSO/OIDC URLs are HTTPS-only and pass DNS-pinned SSRF checks."""
    if url is None:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise HTTPException(status_code=400, detail=f"{field_name} must use https://")
    try:
        await ssrf.assert_safe_url_async(cleaned)
    except ssrf.UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=f"Unsafe {field_name}: {exc}") from exc
    return cleaned


# ---------------------------------------------------------------------------
# Hash-Chained Tamper-Evident Audit Log
# ---------------------------------------------------------------------------

_SHORT_TZ_OFFSET_RE = re.compile(r"([+-]\d{2})$")
_AUDIT_CONTENTION_MARKERS = (
    "23505",
    "40001",
    "unique",
    "duplicate",
    "conflict",
    "serialization",
    "contention",
)


def normalize_audit_timestamp(value: Any) -> str:
    """Normalize any ISO-8601 / PostgreSQL timestamptz value to canonical UTC millisecond ISO string.

    Produces `YYYY-MM-DDTHH:MM:SS.mmmZ` so PostgreSQL's fractional-zero trimming
    (e.g. `.780000+00:00` -> `.78+00` or `.000000+00` -> `+00`) never breaks
    `verify_audit_chain`.
    """
    if value is None:
        return ""
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if not raw:
            return ""
        candidate = raw.replace(" ", "T")
        if candidate.endswith(("Z", "z")):
            candidate = candidate[:-1] + "+00:00"
        else:
            candidate = _SHORT_TZ_OFFSET_RE.sub(r"\1:00", candidate)
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            return raw
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    ms = dt.microsecond // 1000
    return f"{dt.strftime('%Y-%m-%dT%H:%M:%S')}.{ms:03d}Z"


def compute_audit_entry_hash(prev_hash: str, entry: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hash chaining `prev_hash` with canonical entry fields."""
    canonical = {
        "prev_hash": str(prev_hash or GENESIS_HASH),
        "org_id": str(entry.get("org_id")) if entry.get("org_id") is not None else None,
        "bot_id": str(entry.get("bot_id")) if entry.get("bot_id") is not None else None,
        "actor_id": str(entry.get("actor_id")) if entry.get("actor_id") is not None else None,
        "action": str(entry.get("action") or ""),
        "resource_type": str(entry.get("resource_type") or ""),
        "resource_id": str(entry.get("resource_id")) if entry.get("resource_id") is not None else None,
        "payload": entry.get("payload") if isinstance(entry.get("payload"), dict) else {},
        "created_at": normalize_audit_timestamp(entry.get("created_at")),
    }
    serialized = json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def verify_audit_chain(
    entries: list[dict[str, Any]],
    *,
    expected_genesis: str = GENESIS_HASH,
) -> dict[str, Any]:
    """Verify cryptographic continuity and integrity of an ordered sequence of audit rows.

    Returns:
        {"valid": bool, "checked_count": int, "first_broken_index": Optional[int], "reason": Optional[str]}
    """
    if not entries:
        return {
            "valid": True,
            "checked_count": 0,
            "first_broken_index": None,
            "reason": None,
        }

    expected_prev = expected_genesis
    for idx, entry in enumerate(entries):
        actual_prev = str(entry.get("prev_hash") or "")
        if not hmac.compare_digest(actual_prev, expected_prev):
            return {
                "valid": False,
                "checked_count": idx + 1,
                "first_broken_index": idx,
                "reason": "prev_hash_mismatch",
            }
        recomputed = compute_audit_entry_hash(actual_prev, entry)
        stored_hash = str(entry.get("entry_hash") or "")
        if not hmac.compare_digest(stored_hash, recomputed):
            return {
                "valid": False,
                "checked_count": idx + 1,
                "first_broken_index": idx,
                "reason": "entry_hash_mismatch",
            }
        expected_prev = stored_hash

    return {
        "valid": True,
        "checked_count": len(entries),
        "first_broken_index": None,
        "reason": None,
    }


def _is_audit_contention_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _AUDIT_CONTENTION_MARKERS)


async def append_chained_audit_event(
    *,
    org_id: Optional[str],
    action: str,
    resource_type: str,
    resource_id: Optional[str] = None,
    actor_id: Optional[str] = None,
    bot_id: Optional[str] = None,
    payload: Optional[dict[str, Any]] = None,
    created_at: Optional[str] = None,
    max_retries: int = 5,
) -> dict[str, Any]:
    """Append a new entry to `chatty_audit_chain` with optimistic retry on sequence contention."""
    attempts = max(int(max_retries), 1)
    last_row: dict[str, Any] = {}

    for attempt in range(attempts):
        prev_hash = GENESIS_HASH
        try:
            query = supabase.table("chatty_audit_chain").select("seq, entry_hash")
            if org_id:
                query = query.eq("org_id", org_id)
            else:
                query = query.is_("org_id", "null")
            tail = await run_db(lambda q=query: q.order("seq", desc=True).limit(1).execute())
            if tail and tail.data:
                prev_hash = str(tail.data[0].get("entry_hash") or GENESIS_HASH)
        except Exception as exc:
            logger.warning("Failed to read audit chain tip (%s); starting from genesis", exc)

        ts = normalize_audit_timestamp(created_at or datetime.now(timezone.utc))
        row_data: dict[str, Any] = {
            "org_id": org_id,
            "bot_id": bot_id,
            "actor_id": str(actor_id) if actor_id is not None else None,
            "action": action,
            "resource_type": resource_type,
            "resource_id": str(resource_id) if resource_id is not None else None,
            "payload": payload if isinstance(payload, dict) else {},
            "prev_hash": prev_hash,
            "created_at": ts,
        }
        row_data["entry_hash"] = compute_audit_entry_hash(prev_hash, row_data)
        last_row = row_data

        try:
            ins = await run_db(
                lambda r=row_data: supabase.table("chatty_audit_chain").insert(r).execute()
            )
            if ins and ins.data:
                return ins.data[0]
            return row_data
        except Exception as exc:
            if _is_audit_contention_error(exc) and attempt + 1 < attempts:
                logger.info(
                    "Audit chain sequence contention on %s (attempt %d/%d); retrying",
                    action,
                    attempt + 1,
                    attempts,
                )
                await asyncio.sleep(0.01 * (attempt + 1))
                continue
            logger.warning("Failed to persist chained audit event %s (%s)", action, exc)
            return row_data

    return last_row


async def get_and_verify_org_audit_chain(org_id: str, *, limit: int = 1000) -> dict[str, Any]:
    """Fetch ordered audit entries for `org_id` and run cryptographic chain verification."""
    res = await run_db(
        lambda: supabase.table("chatty_audit_chain")
        .select("*")
        .eq("org_id", org_id)
        .order("seq", desc=False)
        .limit(min(max(int(limit), 1), 5000))
        .execute()
    )
    entries = res.data or []
    result = verify_audit_chain(entries)
    return {
        "org_id": org_id,
        "valid": result["valid"],
        "checked_count": result["checked_count"],
        "first_broken_index": result["first_broken_index"],
        "reason": result["reason"],
    }


# ---------------------------------------------------------------------------
# Organizations & RBAC Membership
# ---------------------------------------------------------------------------


def _user_auth_id(user: dict[str, Any]) -> str:
    return str(user.get("auth_user_id") or user.get("user_id") or user.get("id") or "").strip()


async def require_org_role(
    org_id: str,
    user: dict[str, Any],
    allowed_roles: Iterable[str] = VALID_ORG_ROLES,
) -> tuple[dict[str, Any], str]:
    """Authorize a user against an organization and return `(org_row, effective_role)`."""
    allowed = set(allowed_roles)
    org_res = await run_db(
        lambda: supabase.table("chatty_organizations")
        .select("*")
        .eq("id", org_id)
        .limit(1)
        .execute()
    )
    if not org_res or not org_res.data:
        raise HTTPException(status_code=404, detail="Organization not found")
    org = org_res.data[0]

    auth_id = _user_auth_id(user)
    if auth_id and str(org.get("owner_user_id") or "") == auth_id:
        if "owner" not in allowed:
            raise HTTPException(status_code=403, detail="Insufficient organization role")
        return org, "owner"

    email = (user.get("email") or "").strip().lower()
    member_row: Optional[dict[str, Any]] = None
    if auth_id:
        m_res = await run_db(
            lambda: supabase.table("chatty_organization_members")
            .select("*")
            .eq("org_id", org_id)
            .eq("user_id", auth_id)
            .eq("active", True)
            .limit(1)
            .execute()
        )
        if m_res and m_res.data:
            member_row = m_res.data[0]
    if member_row is None and email:
        m_res = await run_db(
            lambda: supabase.table("chatty_organization_members")
            .select("*")
            .eq("org_id", org_id)
            .eq("email", email)
            .eq("active", True)
            .limit(1)
            .execute()
        )
        if m_res and m_res.data:
            member_row = m_res.data[0]

    if not member_row:
        raise HTTPException(status_code=403, detail="Not an active member of this organization")

    role = str(member_row.get("role") or "viewer")
    if role not in allowed:
        raise HTTPException(
            status_code=403,
            detail=f"Role '{role}' is not authorized for this action",
        )
    return org, role


def _is_platform_superadmin(user: dict[str, Any]) -> bool:
    """Return True strictly for platform superadmins (never ordinary self-serve users)."""
    from app.core.config import ADMIN_BYPASS_EMAILS

    email = str(user.get("email") or "").strip().lower()
    role = str(user.get("role") or "").strip().lower()
    return bool(
        (email and email in ADMIN_BYPASS_EMAILS)
        or role in ("superadmin", "super_admin")
        or user.get("is_superadmin") is True
    )


async def _ensure_not_last_active_owner(
    org_id: str,
    *,
    excluding_member_id: Optional[str] = None,
) -> None:
    """Reject any operation that would leave an organization with zero active owners."""
    res = await run_db(
        lambda: supabase.table("chatty_organization_members")
        .select("id")
        .eq("org_id", org_id)
        .eq("role", "owner")
        .eq("active", True)
        .execute()
    )
    remaining = [
        row
        for row in (res.data or [])
        if excluding_member_id is None or str(row.get("id")) != str(excluding_member_id)
    ]
    if not remaining:
        raise HTTPException(
            status_code=400,
            detail="Cannot demote, deactivate, or remove the last active organization owner.",
        )


async def create_organization(
    *,
    name: str,
    slug: str,
    user: dict[str, Any],
    plan: str = "free",
    settings: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    clean_name = (name or "").strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Organization name is required")
    clean_slug = normalize_slug(slug)
    auth_id = _user_auth_id(user)
    if not auth_id:
        raise HTTPException(status_code=401, detail="Authenticated user id required")

    # Never trust self-assigned billing plans from non-superadmin callers
    effective_plan = (plan or "free").strip().lower() if _is_platform_superadmin(user) else "free"

    ins = await run_db(
        lambda: supabase.table("chatty_organizations")
        .insert({
            "name": clean_name,
            "slug": clean_slug,
            "owner_user_id": auth_id,
            "plan": effective_plan,
            "settings": settings or {},
        })
        .execute()
    )
    if not ins or not ins.data:
        raise HTTPException(status_code=500, detail="Failed to create organization")
    org = ins.data[0]

    owner_email = (user.get("email") or f"{auth_id}@local.invalid").strip().lower()
    try:
        await run_db(
            lambda: supabase.table("chatty_organization_members")
            .upsert(
                {
                    "org_id": org["id"],
                    "user_id": auth_id,
                    "email": owner_email,
                    "display_name": user.get("name") or user.get("full_name") or owner_email,
                    "role": "owner",
                    "active": True,
                },
                on_conflict="org_id,email",
            )
            .execute()
        )
    except Exception as exc:
        logger.warning("Failed to seed owner membership for org %s: %s", org["id"], exc)

    await append_chained_audit_event(
        org_id=org["id"],
        actor_id=auth_id,
        action="org.created",
        resource_type="organization",
        resource_id=org["id"],
        payload={"name": clean_name, "slug": clean_slug, "plan": effective_plan},
    )
    return org


async def list_user_organizations(user: dict[str, Any]) -> list[dict[str, Any]]:
    auth_id = _user_auth_id(user)
    email = (user.get("email") or "").strip().lower()
    orgs_by_id: dict[str, dict[str, Any]] = {}

    if auth_id:
        owned = await run_db(
            lambda: supabase.table("chatty_organizations")
            .select("*")
            .eq("owner_user_id", auth_id)
            .execute()
        )
        for o in (owned.data or []):
            orgs_by_id[o["id"]] = {**o, "caller_role": "owner"}

    member_org_ids: dict[str, str] = {}
    if email:
        m_res = await run_db(
            lambda: supabase.table("chatty_organization_members")
            .select("org_id, role")
            .eq("email", email)
            .eq("active", True)
            .execute()
        )
        for row in (m_res.data or []):
            member_org_ids[row["org_id"]] = row.get("role") or "member"

    missing_ids = [oid for oid in member_org_ids if oid not in orgs_by_id]
    if missing_ids:
        extra = await run_db(
            lambda: supabase.table("chatty_organizations")
            .select("*")
            .in_("id", missing_ids)
            .execute()
        )
        for o in (extra.data or []):
            orgs_by_id[o["id"]] = {**o, "caller_role": member_org_ids.get(o["id"], "member")}

    return list(orgs_by_id.values())


async def list_org_members(org_id: str) -> list[dict[str, Any]]:
    res = await run_db(
        lambda: supabase.table("chatty_organization_members")
        .select("*")
        .eq("org_id", org_id)
        .order("created_at", desc=False)
        .execute()
    )
    return res.data or []


async def upsert_org_member(
    *,
    org_id: str,
    email: str,
    role: str,
    actor_id: str,
    caller_role: Optional[str] = None,
    display_name: Optional[str] = None,
    user_id: Optional[str] = None,
    external_id: Optional[str] = None,
    active: bool = True,
) -> dict[str, Any]:
    clean_email = (email or "").strip().lower()
    if not clean_email or "@" not in clean_email:
        raise HTTPException(status_code=400, detail="Valid member email is required")
    if role not in VALID_ORG_ROLES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid role {role!r}; must be one of {list(VALID_ORG_ROLES)}",
        )
    if role == "owner" and caller_role is not None and caller_role != "owner":
        raise HTTPException(
            status_code=403,
            detail="Only an organization owner can invite or assign the 'owner' role.",
        )

    existing_res = await run_db(
        lambda: supabase.table("chatty_organization_members")
        .select("*")
        .eq("org_id", org_id)
        .eq("email", clean_email)
        .limit(1)
        .execute()
    )
    if existing_res and existing_res.data:
        existing = existing_res.data[0]
        if existing.get("role") == "owner":
            if caller_role is not None and caller_role != "owner":
                raise HTTPException(
                    status_code=403,
                    detail="Only an organization owner can modify an organization owner.",
                )
            if bool(existing.get("active", True)) and (role != "owner" or not active):
                await _ensure_not_last_active_owner(org_id, excluding_member_id=existing.get("id"))

    row = {
        "org_id": org_id,
        "email": clean_email,
        "role": role,
        "active": bool(active),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if display_name is not None:
        row["display_name"] = display_name.strip()
    if user_id is not None:
        row["user_id"] = user_id
    if external_id is not None:
        row["external_id"] = external_id

    res = await run_db(
        lambda: supabase.table("chatty_organization_members")
        .upsert(row, on_conflict="org_id,email")
        .execute()
    )
    saved = (res.data or [row])[0]
    await append_chained_audit_event(
        org_id=org_id,
        actor_id=actor_id,
        action="org.member_upserted",
        resource_type="organization_member",
        resource_id=saved.get("id"),
        payload={"email": clean_email, "role": role, "active": bool(active)},
    )
    return saved


async def update_org_member(
    *,
    org_id: str,
    member_id: str,
    actor_id: str,
    caller_role: Optional[str] = None,
    role: Optional[str] = None,
    active: Optional[bool] = None,
    display_name: Optional[str] = None,
) -> dict[str, Any]:
    existing_res = await run_db(
        lambda: supabase.table("chatty_organization_members")
        .select("*")
        .eq("org_id", org_id)
        .eq("id", member_id)
        .limit(1)
        .execute()
    )
    if not existing_res or not existing_res.data:
        raise HTTPException(status_code=404, detail="Member not found")
    existing = existing_res.data[0]
    existing_role = str(existing.get("role") or "member")

    if role is not None and role not in VALID_ORG_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role {role!r}")
    if role == "owner" and caller_role is not None and caller_role != "owner":
        raise HTTPException(
            status_code=403,
            detail="Only an organization owner can promote a member to 'owner'.",
        )
    if existing_role == "owner" and caller_role is not None and caller_role != "owner":
        raise HTTPException(
            status_code=403,
            detail="Only an organization owner can modify or demote an organization owner.",
        )
    if existing_role == "owner" and bool(existing.get("active", True)):
        if (role is not None and role != "owner") or (active is False):
            await _ensure_not_last_active_owner(org_id, excluding_member_id=member_id)

    patch: dict[str, Any] = {"updated_at": datetime.now(timezone.utc).isoformat()}
    if role is not None:
        patch["role"] = role
    if active is not None:
        patch["active"] = bool(active)
    if display_name is not None:
        patch["display_name"] = display_name.strip()

    res = await run_db(
        lambda: supabase.table("chatty_organization_members")
        .update(patch)
        .eq("org_id", org_id)
        .eq("id", member_id)
        .execute()
    )
    updated = (res.data or [{**existing, **patch}])[0]
    await append_chained_audit_event(
        org_id=org_id,
        actor_id=actor_id,
        action="org.member_updated",
        resource_type="organization_member",
        resource_id=member_id,
        payload={k: v for k, v in patch.items() if k != "updated_at"},
    )
    return updated


async def delete_org_member(
    *,
    org_id: str,
    member_id: str,
    actor_id: str,
    caller_role: Optional[str] = None,
) -> None:
    existing_res = await run_db(
        lambda: supabase.table("chatty_organization_members")
        .select("id, email, role, active")
        .eq("org_id", org_id)
        .eq("id", member_id)
        .limit(1)
        .execute()
    )
    if not existing_res or not existing_res.data:
        raise HTTPException(status_code=404, detail="Member not found")
    member = existing_res.data[0]
    if member.get("role") == "owner":
        if caller_role is not None and caller_role != "owner":
            raise HTTPException(
                status_code=403,
                detail="Only an organization owner can remove an organization owner.",
            )
        if bool(member.get("active", True)):
            await _ensure_not_last_active_owner(org_id, excluding_member_id=member_id)

    await run_db(
        lambda: supabase.table("chatty_organization_members")
        .delete()
        .eq("org_id", org_id)
        .eq("id", member_id)
        .execute()
    )
    await append_chained_audit_event(
        org_id=org_id,
        actor_id=actor_id,
        action="org.member_removed",
        resource_type="organization_member",
        resource_id=member_id,
        payload={"email": member.get("email"), "role": member.get("role")},
    )


# ---------------------------------------------------------------------------
# Enterprise SSO (SAML 2.0 & OIDC) + Domain Discovery
# ---------------------------------------------------------------------------


def generate_domain_verification_token() -> str:
    """Mint a unique DNS TXT verification token (`chatty-sso-verify=<token>`)."""
    return f"chatty-sso-verify={secrets.token_urlsafe(24)}"


async def lookup_dns_txt_records(domain: str) -> list[str]:
    """Resolve DNS TXT records for `_chatty-sso.<domain>` and `<domain>`."""
    def _resolve() -> list[str]:
        import dns.resolver  # noqa: PLC0415

        records: list[str] = []
        resolver = dns.resolver.Resolver()
        resolver.lifetime = 5.0
        for host in (f"_chatty-sso.{domain}", domain):
            try:
                answers = resolver.resolve(host, "TXT")
                for rdata in answers:
                    chunks = getattr(rdata, "strings", None)
                    if chunks:
                        records.append(b"".join(chunks).decode("utf-8", errors="ignore").strip())
                    else:
                        records.append(rdata.to_text().strip().strip('"'))
            except Exception:
                continue
        return records

    return await asyncio.to_thread(_resolve)


def sanitize_sso_connection(row: dict[str, Any]) -> dict[str, Any]:
    """Strip encrypted secrets before returning an SSO connection to callers."""
    clean = dict(row)
    enc = clean.pop("client_secret_encrypted", None)
    clean["has_client_secret"] = bool(enc)
    clean.setdefault("claimed_domains", [])
    clean.setdefault("verified_domains", [])
    return clean


async def create_sso_connection(
    *,
    org_id: str,
    actor_id: str,
    protocol: str,
    display_name: str = "Enterprise SSO",
    entity_id: Optional[str] = None,
    issuer_url: Optional[str] = None,
    sso_url: Optional[str] = None,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    x509_cert_pem: Optional[str] = None,
    claimed_domains: Optional[list[str]] = None,
    verified_domains: Optional[list[str]] = None,
    enforced: bool = False,
    enabled: bool = True,
) -> dict[str, Any]:
    proto = (protocol or "").strip().lower()
    if proto not in VALID_SSO_PROTOCOLS:
        raise HTTPException(status_code=400, detail="protocol must be 'saml2' or 'oidc'")

    safe_issuer = await validate_sso_url(issuer_url, "issuer_url")
    safe_sso_url = await validate_sso_url(sso_url, "sso_url")
    if proto == "oidc" and not safe_issuer:
        raise HTTPException(status_code=400, detail="issuer_url is required for OIDC SSO")
    if proto == "saml2" and not safe_sso_url:
        raise HTTPException(status_code=400, detail="sso_url is required for SAML 2.0 SSO")

    # Never allow caller-supplied domains directly into verified_domains (anti-domain-squatting).
    raw_domains = [*(claimed_domains or []), *(verified_domains or [])]
    norm_claimed = sorted({normalize_domain(d) for d in raw_domains if d and d.strip()})
    verification_token = generate_domain_verification_token()
    secret_enc = encrypt_secret(client_secret.strip()) if (client_secret and client_secret.strip()) else None

    payload = {
        "org_id": org_id,
        "protocol": proto,
        "display_name": (display_name or "Enterprise SSO").strip(),
        "entity_id": entity_id.strip() if entity_id else None,
        "issuer_url": safe_issuer,
        "sso_url": safe_sso_url,
        "client_id": client_id.strip() if client_id else None,
        "client_secret_encrypted": secret_enc,
        "x509_cert_pem": x509_cert_pem.strip() if x509_cert_pem else None,
        "claimed_domains": norm_claimed,
        "verified_domains": [],
        "domain_verification_token": verification_token,
        "enforced": bool(enforced),
        "enabled": bool(enabled),
    }
    res = await run_db(
        lambda: supabase.table("chatty_sso_connections").insert(payload).execute()
    )
    saved = (res.data or [payload])[0]
    await append_chained_audit_event(
        org_id=org_id,
        actor_id=actor_id,
        action="sso.connection_created",
        resource_type="sso_connection",
        resource_id=saved.get("id"),
        payload={
            "protocol": proto,
            "claimed_domains": norm_claimed,
            "verified_domains": [],
            "enforced": bool(enforced),
            "enabled": bool(enabled),
        },
    )
    return sanitize_sso_connection(saved)


async def list_sso_connections(org_id: str) -> list[dict[str, Any]]:
    res = await run_db(
        lambda: supabase.table("chatty_sso_connections")
        .select("*")
        .eq("org_id", org_id)
        .order("created_at", desc=False)
        .execute()
    )
    return [sanitize_sso_connection(row) for row in (res.data or [])]


async def update_sso_connection(
    *,
    org_id: str,
    connection_id: str,
    actor_id: str,
    updates: dict[str, Any],
) -> dict[str, Any]:
    existing = await run_db(
        lambda: supabase.table("chatty_sso_connections")
        .select("*")
        .eq("org_id", org_id)
        .eq("id", connection_id)
        .limit(1)
        .execute()
    )
    if not existing or not existing.data:
        raise HTTPException(status_code=404, detail="SSO connection not found")
    current = existing.data[0]

    patch: dict[str, Any] = {"updated_at": datetime.now(timezone.utc).isoformat()}
    if "display_name" in updates and updates["display_name"] is not None:
        patch["display_name"] = str(updates["display_name"]).strip()
    if "entity_id" in updates:
        patch["entity_id"] = updates["entity_id"].strip() if updates["entity_id"] else None
    if "issuer_url" in updates:
        patch["issuer_url"] = await validate_sso_url(updates["issuer_url"], "issuer_url")
    if "sso_url" in updates:
        patch["sso_url"] = await validate_sso_url(updates["sso_url"], "sso_url")
    if "client_id" in updates:
        patch["client_id"] = updates["client_id"].strip() if updates["client_id"] else None
    if "client_secret" in updates and updates["client_secret"]:
        patch["client_secret_encrypted"] = encrypt_secret(str(updates["client_secret"]).strip())
    if "x509_cert_pem" in updates:
        patch["x509_cert_pem"] = updates["x509_cert_pem"].strip() if updates["x509_cert_pem"] else None
    if ("claimed_domains" in updates and updates["claimed_domains"] is not None) or (
        "verified_domains" in updates and updates["verified_domains"] is not None
    ):
        raw_domains = [
            *(updates.get("claimed_domains") or []),
            *(updates.get("verified_domains") or []),
        ]
        new_claimed = sorted({normalize_domain(d) for d in raw_domains if d and d.strip()})
        # Keep only already-verified domains that remain claimed; never self-verify new domains
        already_verified = set(current.get("verified_domains") or [])
        patch["claimed_domains"] = new_claimed
        patch["verified_domains"] = sorted(d for d in new_claimed if d in already_verified)
        if not current.get("domain_verification_token"):
            patch["domain_verification_token"] = generate_domain_verification_token()
    if "enforced" in updates and updates["enforced"] is not None:
        patch["enforced"] = bool(updates["enforced"])
    if "enabled" in updates and updates["enabled"] is not None:
        patch["enabled"] = bool(updates["enabled"])

    res = await run_db(
        lambda: supabase.table("chatty_sso_connections")
        .update(patch)
        .eq("org_id", org_id)
        .eq("id", connection_id)
        .execute()
    )
    saved = (res.data or [{**current, **patch}])[0]
    await append_chained_audit_event(
        org_id=org_id,
        actor_id=actor_id,
        action="sso.connection_updated",
        resource_type="sso_connection",
        resource_id=connection_id,
        payload={k: v for k, v in patch.items() if k not in ("client_secret_encrypted", "updated_at")},
    )
    return sanitize_sso_connection(saved)


async def verify_sso_domain(
    *,
    org_id: str,
    connection_id: str,
    domain: str,
    actor_id: str,
) -> dict[str, Any]:
    """Verify DNS TXT ownership of a claimed SSO domain and enforce uniqueness across orgs."""
    target_domain = normalize_domain(domain)

    existing = await run_db(
        lambda: supabase.table("chatty_sso_connections")
        .select("*")
        .eq("org_id", org_id)
        .eq("id", connection_id)
        .limit(1)
        .execute()
    )
    if not existing or not existing.data:
        raise HTTPException(status_code=404, detail="SSO connection not found")
    conn = existing.data[0]

    claimed = list(conn.get("claimed_domains") or [])
    verified = list(conn.get("verified_domains") or [])
    if target_domain not in claimed and target_domain not in verified:
        raise HTTPException(
            status_code=400,
            detail=f"Domain '{target_domain}' must be listed in claimed_domains before verification.",
        )

    expected_token = str(conn.get("domain_verification_token") or "").strip()
    if not expected_token:
        raise HTTPException(
            status_code=400,
            detail="SSO connection is missing a domain_verification_token.",
        )

    # Enforce global domain uniqueness across organizations
    conflicts_res = await run_db(
        lambda: supabase.table("chatty_sso_connections")
        .select("id, org_id, verified_domains")
        .contains("verified_domains", [target_domain])
        .execute()
    )
    for other in (conflicts_res.data or []):
        if str(other.get("org_id")) != str(org_id):
            raise HTTPException(
                status_code=409,
                detail=f"Domain '{target_domain}' is already verified by another organization.",
            )

    txt_records = await lookup_dns_txt_records(target_domain)
    matched = any(
        isinstance(rec, str) and hmac.compare_digest(rec.strip(), expected_token)
        for rec in txt_records
    )
    if not matched:
        raise HTTPException(
            status_code=400,
            detail=(
                f"DNS TXT verification failed for '{target_domain}'. "
                f"Publish a TXT record containing '{expected_token}' at "
                f"_chatty-sso.{target_domain} or {target_domain} and retry."
            ),
        )

    new_verified = sorted(set(verified) | {target_domain})
    patch = {
        "verified_domains": new_verified,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    res = await run_db(
        lambda: supabase.table("chatty_sso_connections")
        .update(patch)
        .eq("org_id", org_id)
        .eq("id", connection_id)
        .execute()
    )
    saved = (res.data or [{**conn, **patch}])[0]
    await append_chained_audit_event(
        org_id=org_id,
        actor_id=actor_id,
        action="sso.domain_verified",
        resource_type="sso_connection",
        resource_id=connection_id,
        payload={"domain": target_domain, "verified_domains": new_verified},
    )
    return {
        "verified": True,
        "domain": target_domain,
        "connection": sanitize_sso_connection(saved),
    }


async def delete_sso_connection(*, org_id: str, connection_id: str, actor_id: str) -> None:
    existing = await run_db(
        lambda: supabase.table("chatty_sso_connections")
        .select("id, protocol")
        .eq("org_id", org_id)
        .eq("id", connection_id)
        .limit(1)
        .execute()
    )
    if not existing or not existing.data:
        raise HTTPException(status_code=404, detail="SSO connection not found")
    await run_db(
        lambda: supabase.table("chatty_sso_connections")
        .delete()
        .eq("org_id", org_id)
        .eq("id", connection_id)
        .execute()
    )
    await append_chained_audit_event(
        org_id=org_id,
        actor_id=actor_id,
        action="sso.connection_deleted",
        resource_type="sso_connection",
        resource_id=connection_id,
        payload={"protocol": existing.data[0].get("protocol")},
    )


async def discover_sso_for_email(email: str) -> dict[str, Any]:
    """Return safe public SSO discovery metadata for an email domain."""
    clean = (email or "").strip().lower()
    if "@" not in clean:
        raise HTTPException(status_code=400, detail="Valid email address required")
    _, _, domain_part = clean.partition("@")
    domain = normalize_domain(domain_part)

    res = await run_db(
        lambda: supabase.table("chatty_sso_connections")
        .select("id, org_id, protocol, display_name, issuer_url, sso_url, enforced, enabled, verified_domains")
        .eq("enabled", True)
        .contains("verified_domains", [domain])
        .limit(1)
        .execute()
    )
    rows = res.data or []
    if not rows:
        return {"sso_available": False, "enforced": False, "domain": domain}

    conn = rows[0]
    return {
        "sso_available": True,
        "enforced": bool(conn.get("enforced")),
        "domain": domain,
        "connection_id": conn.get("id"),
        "org_id": conn.get("org_id"),
        "protocol": conn.get("protocol"),
        "display_name": conn.get("display_name") or "Enterprise SSO",
        "sso_url": conn.get("sso_url"),
        "issuer_url": conn.get("issuer_url"),
    }


# ---------------------------------------------------------------------------
# SCIM 2.0 Provisioning (RFC 7643 / RFC 7644)
# ---------------------------------------------------------------------------


def scim_error_body(detail: str, status_code: int, scim_type: Optional[str] = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schemas": [SCIM_ERROR_SCHEMA],
        "detail": detail,
        "status": str(status_code),
    }
    if scim_type:
        body["scimType"] = scim_type
    return body


def member_to_scim_user(member: dict[str, Any]) -> dict[str, Any]:
    """Serialize a `chatty_organization_members` row as an RFC 7643 SCIM User."""
    email = str(member.get("email") or "")
    display_name = str(member.get("display_name") or email)
    parts = display_name.split(" ", 1)
    given_name = parts[0] if parts else display_name
    family_name = parts[1] if len(parts) > 1 else ""
    return {
        "schemas": [SCIM_USER_SCHEMA],
        "id": str(member.get("id") or ""),
        "externalId": member.get("external_id"),
        "userName": email,
        "displayName": display_name,
        "name": {
            "formatted": display_name,
            "givenName": given_name,
            "familyName": family_name,
        },
        "emails": [{"value": email, "type": "work", "primary": True}],
        "active": bool(member.get("active", True)),
        "roles": [{"value": member.get("role") or "member", "primary": True}],
        "meta": {
            "resourceType": "User",
            "created": member.get("created_at"),
            "lastModified": member.get("updated_at") or member.get("created_at"),
        },
    }


async def create_scim_token(*, org_id: str, name: str, actor_id: str) -> dict[str, Any]:
    raw_token, token_hash, prefix = generate_scim_token()
    ins = await run_db(
        lambda: supabase.table("chatty_scim_tokens")
        .insert({
            "org_id": org_id,
            "name": (name or "SCIM Provisioning Token").strip(),
            "token_hash": token_hash,
            "prefix": prefix,
            "created_by": actor_id,
        })
        .execute()
    )
    row = (ins.data or [{}])[0]
    await append_chained_audit_event(
        org_id=org_id,
        actor_id=actor_id,
        action="scim.token_created",
        resource_type="scim_token",
        resource_id=row.get("id"),
        payload={"name": name, "prefix": prefix},
    )
    return {
        "id": row.get("id"),
        "org_id": org_id,
        "name": row.get("name") or name,
        "prefix": prefix,
        "token": raw_token,
        "created_at": row.get("created_at"),
    }


async def authenticate_scim_bearer(authorization: Optional[str]) -> dict[str, Any]:
    """Authenticate a SCIM 2.0 Bearer token with constant-time SHA-256 hash comparison."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401,
            detail=scim_error_body("Missing SCIM Bearer token", 401),
        )
    raw = authorization.split(" ", 1)[1].strip()
    if not raw:
        raise HTTPException(
            status_code=401,
            detail=scim_error_body("Empty SCIM Bearer token", 401),
        )
    candidate_hash = hash_scim_token(raw)
    prefix = raw[:16]

    res = await run_db(
        lambda: supabase.table("chatty_scim_tokens")
        .select("*")
        .eq("prefix", prefix)
        .is_("revoked_at", "null")
        .limit(5)
        .execute()
    )
    matched: Optional[dict[str, Any]] = None
    for row in (res.data or []):
        stored_hash = str(row.get("token_hash") or "")
        if stored_hash and hmac.compare_digest(stored_hash, candidate_hash):
            matched = row
            break

    # Fallback lookup by exact hash for tokens minted with custom prefixes
    if matched is None:
        direct = await run_db(
            lambda: supabase.table("chatty_scim_tokens")
            .select("*")
            .eq("token_hash", candidate_hash)
            .is_("revoked_at", "null")
            .limit(1)
            .execute()
        )
        for row in (direct.data or []):
            stored_hash = str(row.get("token_hash") or "")
            if stored_hash and hmac.compare_digest(stored_hash, candidate_hash):
                matched = row
                break

    if matched is None or matched.get("revoked_at") is not None:
        raise HTTPException(
            status_code=401,
            detail=scim_error_body("Invalid or revoked SCIM Bearer token", 401),
        )

    try:
        await run_db(
            lambda: supabase.table("chatty_scim_tokens")
            .update({"last_used_at": datetime.now(timezone.utc).isoformat()})
            .eq("id", matched["id"])
            .execute()
        )
    except Exception:
        pass
    return matched


async def scim_list_users(
    org_id: str,
    *,
    filter_expr: Optional[str] = None,
    start_index: int = 1,
    count: int = 100,
) -> dict[str, Any]:
    query = supabase.table("chatty_organization_members").select("*").eq("org_id", org_id)
    if filter_expr:
        match = _SCIM_FILTER_RE.match(filter_expr)
        if not match:
            raise HTTPException(
                status_code=400,
                detail=scim_error_body("Unsupported SCIM filter expression", 400, "invalidFilter"),
            )
        attr, val = match.group(1).lower(), match.group(2).strip()
        if attr in ("username", "emails.value"):
            query = query.eq("email", val.lower())
        elif attr == "externalid":
            query = query.eq("external_id", val)

    res = await run_db(lambda: query.order("created_at", desc=False).execute())
    rows = res.data or []
    total = len(rows)
    start_zero = max(int(start_index) - 1, 0)
    limit = min(max(int(count), 1), 500)
    sliced = rows[start_zero : start_zero + limit]
    return {
        "schemas": [SCIM_LIST_SCHEMA],
        "totalResults": total,
        "startIndex": start_zero + 1,
        "itemsPerPage": len(sliced),
        "Resources": [member_to_scim_user(r) for r in sliced],
    }


def _extract_scim_email(payload: dict[str, Any]) -> str:
    emails = payload.get("emails") or []
    if isinstance(emails, list):
        for item in emails:
            if isinstance(item, dict) and item.get("primary") and item.get("value"):
                return str(item["value"]).strip().lower()
        for item in emails:
            if isinstance(item, dict) and item.get("value"):
                return str(item["value"]).strip().lower()
    return str(payload.get("userName") or "").strip().lower()


def _extract_scim_display_name(payload: dict[str, Any], fallback: str) -> str:
    if payload.get("displayName"):
        return str(payload["displayName"]).strip()
    name_obj = payload.get("name")
    if isinstance(name_obj, dict):
        if name_obj.get("formatted"):
            return str(name_obj["formatted"]).strip()
        combined = " ".join(
            part for part in (name_obj.get("givenName"), name_obj.get("familyName")) if part
        ).strip()
        if combined:
            return combined
    return fallback


def _extract_scim_role(payload: dict[str, Any], default: str = "member") -> str:
    roles = payload.get("roles") or []
    if isinstance(roles, list):
        for r in roles:
            val = r.get("value") if isinstance(r, dict) else r
            if isinstance(val, str) and val.lower() in VALID_ORG_ROLES:
                return val.lower()
    return default


async def scim_create_user(org_id: str, payload: dict[str, Any], actor_id: str) -> dict[str, Any]:
    email = _extract_scim_email(payload)
    if not email or "@" not in email:
        raise HTTPException(
            status_code=400,
            detail=scim_error_body("SCIM userName or primary email is required", 400, "invalidValue"),
        )
    display_name = _extract_scim_display_name(payload, email)
    role = _extract_scim_role(payload, "member")
    active = bool(payload.get("active", True))
    external_id = payload.get("externalId")

    member = await upsert_org_member(
        org_id=org_id,
        email=email,
        role=role,
        actor_id=actor_id,
        caller_role="admin",
        display_name=display_name,
        external_id=str(external_id) if external_id is not None else None,
        active=active,
    )
    return member_to_scim_user(member)


def apply_scim_patch_operations(
    existing: dict[str, Any],
    patch_payload: dict[str, Any],
) -> dict[str, Any]:
    """Pure RFC 7644 PatchOp evaluator returning column updates for `chatty_organization_members`."""
    updates: dict[str, Any] = {}
    operations = patch_payload.get("Operations")

    # Also support direct shorthand {"active": false} from simple IdP connectors
    if not isinstance(operations, list):
        if "active" in patch_payload:
            updates["active"] = bool(patch_payload["active"])
        if "displayName" in patch_payload:
            updates["display_name"] = str(patch_payload["displayName"]).strip()
        if "externalId" in patch_payload:
            updates["external_id"] = str(patch_payload["externalId"])
        return updates

    for op_item in operations:
        if not isinstance(op_item, dict):
            continue
        op = str(op_item.get("op") or "replace").strip().lower()
        path = str(op_item.get("path") or "").strip().lower()
        val = op_item.get("value")

        if op in ("replace", "add"):
            if not path and isinstance(val, dict):
                if "active" in val:
                    updates["active"] = bool(val["active"])
                if "displayName" in val:
                    updates["display_name"] = str(val["displayName"]).strip()
                if "userName" in val and "@" in str(val["userName"]):
                    updates["email"] = str(val["userName"]).strip().lower()
                if "externalId" in val:
                    updates["external_id"] = str(val["externalId"])
                if "roles" in val:
                    updates["role"] = _extract_scim_role(val, existing.get("role") or "member")
            elif path == "active":
                if isinstance(val, str):
                    updates["active"] = val.strip().lower() == "true"
                else:
                    updates["active"] = bool(val)
            elif path == "displayname":
                updates["display_name"] = str(val or "").strip()
            elif path in ("username", "emails[type eq \"work\"].value"):
                if isinstance(val, str) and "@" in val:
                    updates["email"] = val.strip().lower()
            elif path == "externalid":
                updates["external_id"] = str(val) if val is not None else None
            elif path == "roles":
                updates["role"] = _extract_scim_role({"roles": val if isinstance(val, list) else [val]}, existing.get("role") or "member")
        elif op == "remove":
            if path == "externalid":
                updates["external_id"] = None
            elif path == "active":
                updates["active"] = False

    return updates


async def scim_patch_user(
    org_id: str,
    user_id: str,
    patch_payload: dict[str, Any],
    actor_id: str,
) -> dict[str, Any]:
    existing_res = await run_db(
        lambda: supabase.table("chatty_organization_members")
        .select("*")
        .eq("org_id", org_id)
        .eq("id", user_id)
        .limit(1)
        .execute()
    )
    if not existing_res or not existing_res.data:
        raise HTTPException(
            status_code=404,
            detail=scim_error_body("SCIM user not found", 404),
        )
    existing = existing_res.data[0]
    updates = apply_scim_patch_operations(existing, patch_payload)
    if existing.get("role") == "owner" or updates.get("role") == "owner":
        raise HTTPException(
            status_code=403,
            detail=scim_error_body("SCIM cannot assign or modify the organization 'owner' role", 403),
        )
    updates["updated_at"] = datetime.now(timezone.utc).isoformat()

    res = await run_db(
        lambda: supabase.table("chatty_organization_members")
        .update(updates)
        .eq("org_id", org_id)
        .eq("id", user_id)
        .execute()
    )
    updated = (res.data or [{**existing, **updates}])[0]
    action = "scim.user_deprovisioned" if updates.get("active") is False else "scim.user_updated"
    await append_chained_audit_event(
        org_id=org_id,
        actor_id=actor_id,
        action=action,
        resource_type="organization_member",
        resource_id=user_id,
        payload={k: v for k, v in updates.items() if k != "updated_at"},
    )
    return member_to_scim_user(updated)
