"""Per-bot team-member permission tabs for the managed Supabase path."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from app.core.clients import supabase
from app.core.db import run_db

ALL_TABS = (
    "overview",
    "workspace",
    "customizer",
    "knowledge",
    "playground",
    "inbox",
    "campaigns",
    "flow_builder",
    "leads",
    "feedback",
    "map",
    "meetings",
    "mailbox",
    "orders",
    "notifications",
    "audit_log",
    "analytics",
    "integrations",
    "voice",
    "mcp",
    "developer",
    "billing",
    "settings",
    "team",
    # Legacy aliases preserved for database backward compatibility
    "sources",
    "design",
    "byok",
    "webhooks",
)
OWNER_ONLY_TABS = frozenset({"billing", "byok"})

VALID_ROLES = ("owner", "admin", "agent", "editor", "billing_manager", "viewer")

ROLE_PERMISSIONS: dict[str, list[str]] = {
    "owner": list(ALL_TABS),
    "admin": [
        "overview", "workspace", "customizer", "knowledge", "playground",
        "inbox", "campaigns", "flow_builder", "leads", "feedback", "map",
        "meetings", "mailbox", "orders", "notifications", "audit_log", "analytics",
        "integrations", "voice", "mcp", "developer", "settings", "team",
        "sources", "design", "webhooks",
    ],
    "agent": [
        "overview", "inbox", "playground", "meetings", "mailbox", "orders", "leads", "feedback",
    ],
    "editor": [
        "overview", "customizer", "knowledge", "playground", "flow_builder",
        "campaigns", "voice", "inbox", "sources", "design",
    ],
    "billing_manager": [
        "overview", "billing", "orders", "analytics",
    ],
    "viewer": [
        "overview", "leads", "feedback", "map", "analytics", "audit_log", "inbox",
    ],
}

DEFAULT_ADMIN_PERMISSIONS = ROLE_PERMISSIONS["admin"]
DEFAULT_AGENT_PERMISSIONS = ROLE_PERMISSIONS["agent"]

TAB_EQUIVALENTS: dict[str, set[str]] = {
    "sources": {"sources", "knowledge"},
    "knowledge": {"sources", "knowledge"},
    "design": {"design", "customizer", "flow_builder"},
    "customizer": {"design", "customizer"},
    "flow_builder": {"design", "flow_builder"},
    "webhooks": {"webhooks", "developer", "mcp"},
    "developer": {"webhooks", "developer"},
    "mcp": {"webhooks", "mcp"},
    "byok": {"byok"},
    "settings": {"settings"},
    "voice": {"voice", "settings"},
    "calendar": {"meetings"},
    "meetings": {"meetings", "calendar"},
    "orders": {"orders", "billing", "inbox"},
}


def default_permissions_for_role(role: str) -> list[str]:
    return list(ROLE_PERMISSIONS.get(role, ROLE_PERMISSIONS["agent"]))


async def get_bot_role_and_permissions(bot_id: str, user: dict[str, Any]) -> tuple[str, list[str]]:
    if user.get("auth_type") == "api_key":
        principal_bot_id = user.get("principal_bot_id")
        if principal_bot_id and str(principal_bot_id) != str(bot_id):
            raise HTTPException(
                status_code=403,
                detail="This API key is only authorized for its assigned bot",
            )

    auth_id = user.get("auth_user_id") or user.get("user_id") or user.get("id")
    owned = await run_db(lambda: supabase.table("chatty_bots").select("id").eq(
        "id", bot_id).eq("user_id", auth_id).execute())
    if owned.data:
        return "owner", list(ALL_TABS)

    email = (user.get("email") or "").strip().lower()
    if email:
        members = await run_db(lambda: supabase.table("chatty_team_members").select(
            "role, permissions").eq("bot_id", bot_id).eq("email", email.lower()).limit(1).execute())
        if members.data:
            row = members.data[0]
            role = row.get("role") or "agent"
            configured = row.get("permissions")
            # Older invitations stored NULL/[] instead of materializing the
            # role defaults. Normalize them at the authorization boundary so
            # team/me and write routes make the same decision.
            return role, list(configured) if configured else default_permissions_for_role(role)
    raise HTTPException(status_code=403, detail="Unauthorized")


async def verify_bot_permission(
    bot_id_or_user: str | dict[str, Any],
    user_or_bot_id: dict[str, Any] | str,
    tab: str = "",
    required_tab: str | None = None,
) -> str:
    if isinstance(bot_id_or_user, str):
        bot_id = bot_id_or_user
        user = user_or_bot_id if isinstance(user_or_bot_id, dict) else {}
    else:
        user = bot_id_or_user
        bot_id = str(user_or_bot_id)

    target_tab = required_tab or tab or "settings"
    role, permissions = await get_bot_role_and_permissions(bot_id, user)
    if role == "owner":
        return role
    # Strictly enforce owner-only tabs BEFORE checking tab permissions or TAB_EQUIVALENTS.
    # `byok` is strictly owner-only; `billing` is permitted for `owner` and `billing_manager`.
    if target_tab == "byok":
        raise HTTPException(
            status_code=403,
            detail="Only the bot owner can access 'byok' for this bot",
        )
    if target_tab == "billing":
        if role == "billing_manager" and "billing" in permissions:
            return role
        raise HTTPException(
            status_code=403,
            detail="Only the bot owner or a billing manager can access 'billing' for this bot",
        )
    if target_tab in OWNER_ONLY_TABS:
        raise HTTPException(
            status_code=403,
            detail=f"Only the bot owner can access '{target_tab}' for this bot",
        )
    if target_tab in permissions:
        return role
    equivalents = TAB_EQUIVALENTS.get(target_tab, set())
    if any(eq in permissions for eq in equivalents):
        return role
    raise HTTPException(status_code=403, detail=f"You don't have access to '{target_tab}' for this bot")
