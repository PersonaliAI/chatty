"""Resolve a Chatty tenant (owner user + bot) for the voice agent.

Supports two modes:
  * **Multi-tenant dynamic resolution (default, ``organization_email=None``)**:
    Resolves ``bot_id`` (from LiveKit room dispatch metadata or ``CHATTY_BOT_ID``)
    directly in ``chatty_bots``, then loads that bot's owning user from ``users``
    and verifies the ownership linkage.
  * **Optional single-tenant pinning (``VOICE_ORGANIZATION_EMAIL`` configured)**:
    Pins the worker to one explicit owner email and verifies that any requested
    ``bot_id`` belongs strictly to that owner.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .bootstrap import ChattyModules, load_chatty_core, load_chatty_modules
from .config import VoiceSettings


class OrganizationError(RuntimeError):
    """Raised when the configured account or bot cannot be resolved safely."""


@dataclass(frozen=True, slots=True)
class OrganizationContext:
    """Tenant-scoped data passed to tools and RAG."""

    owner_user: dict[str, Any]
    bot: dict[str, Any]
    modules: ChattyModules

    @property
    def supabase(self) -> Any:
        return self.modules.supabase


class OrganizationRepository:
    """Tenant resolver supporting dynamic multi-tenant bot lookup and optional email pinning."""

    def __init__(self, settings: VoiceSettings, *, load_plugins: bool = True) -> None:
        self.settings = settings
        self.modules = (
            load_chatty_modules(settings)
            if load_plugins
            else load_chatty_core(settings)
        )

    async def _resolve_dynamic_by_bot_id(self, selected_bot_id: str) -> OrganizationContext:
        """Resolve bot -> owner user dynamically for multi-tenant voice rooms."""
        if not selected_bot_id:
            raise OrganizationError(
                "No bot_id provided. Pass bot_id in room dispatch metadata, "
                "set CHATTY_BOT_ID, or configure VOICE_ORGANIZATION_EMAIL."
            )

        try:
            bot_result = await self.modules.run_db(
                lambda: (
                    self.modules.supabase.table("chatty_bots")
                    .select("*")
                    .eq("id", selected_bot_id)
                    .limit(1)
                    .execute()
                )
            )
        except Exception as exc:
            error_text = str(exc).lower()
            if "chatty_bots" in error_text and (
                "schema cache" in error_text or "pgrst205" in error_text
            ):
                raise OrganizationError(
                    "The connected Supabase project is missing public.chatty_bots. "
                    "Apply the Chatty Supabase migrations to the intended local "
                    "project, then rerun the account check."
                ) from exc
            raise OrganizationError(
                f"Could not query Chatty bot {selected_bot_id} ({type(exc).__name__})."
            ) from exc

        bots = bot_result.data or []
        if not bots:
            raise OrganizationError(f"Bot {selected_bot_id} was not found in Chatty.")

        bot = bots[0]
        owner_auth_id = bot.get("user_id")
        if not owner_auth_id:
            raise OrganizationError(f"Bot {selected_bot_id} has no owning user_id.")

        try:
            user_result = await self.modules.run_db(
                lambda: (
                    self.modules.supabase.table("users")
                    .select("*")
                    .eq("auth_user_id", owner_auth_id)
                    .limit(1)
                    .execute()
                )
            )
            users = user_result.data or []
            # Compatibility fallback for local test fixtures that store the owner id in users.id
            if not users:
                fallback_result = await self.modules.run_db(
                    lambda: (
                        self.modules.supabase.table("users")
                        .select("*")
                        .eq("id", owner_auth_id)
                        .limit(1)
                        .execute()
                    )
                )
                users = fallback_result.data or []
        except Exception as exc:
            raise OrganizationError(
                f"Could not query owner user for bot {selected_bot_id} ({type(exc).__name__})."
            ) from exc

        if not users:
            raise OrganizationError(
                f"No owning Chatty user found for bot {selected_bot_id}."
            )

        owner = users[0]
        owner_ids = {v for v in (owner.get("auth_user_id"), owner.get("id")) if v}
        if owner_auth_id not in owner_ids:
            raise OrganizationError(
                "Resolved bot failed the organization ownership check."
            )
        return OrganizationContext(owner_user=owner, bot=bot, modules=self.modules)

    async def resolve(self, bot_id_override: str | None = None) -> OrganizationContext:
        """Resolve the tenant owner and bot.

        * When ``VOICE_ORGANIZATION_EMAIL`` is unset (``None``), dynamically
          resolves ``bot_id`` -> ``chatty_bots`` -> owning user in ``users``.
        * When ``VOICE_ORGANIZATION_EMAIL`` is configured, pins resolution to
          that owner email so a room can never switch the worker to another account.
        """
        selected_bot_id = (bot_id_override or self.settings.chatty_bot_id or "").strip()
        email = (self.settings.organization_email or "").strip().lower()
        if not email:
            return await self._resolve_dynamic_by_bot_id(selected_bot_id)

        try:
            user_result = await self.modules.run_db(
                lambda: (
                    self.modules.supabase.table("users")
                    .select("*")
                    .eq("email", email)
                    .limit(1)
                    .execute()
                )
            )
        except Exception as exc:
            raise OrganizationError(
                f"Could not query the Chatty users table for {email} "
                f"({type(exc).__name__})."
            ) from exc
        users = user_result.data or []
        if not users:
            raise OrganizationError(
                f"No Chatty user found for {email}. Check SUPABASE_URL, "
                "SUPABASE_SECRET_KEY, and VOICE_ORGANIZATION_EMAIL."
            )

        owner = users[0]
        owner_auth_id = owner.get("auth_user_id") or owner.get("id")
        if not owner_auth_id:
            raise OrganizationError(f"Chatty user {email} has no database id.")

        bots_query = (
            self.modules.supabase.table("chatty_bots")
            .select("*")
            .eq("user_id", owner_auth_id)
        )
        try:
            bot_result = await self.modules.run_db(
                lambda: bots_query.order("created_at", desc=True).execute()
            )
        except Exception as exc:
            error_text = str(exc).lower()
            if "chatty_bots" in error_text and (
                "schema cache" in error_text or "pgrst205" in error_text
            ):
                raise OrganizationError(
                    "The connected Supabase project is missing public.chatty_bots. "
                    "Apply the Chatty Supabase migrations to the intended local "
                    "project, then rerun the account check."
                ) from exc
            raise OrganizationError(
                f"Could not query Chatty bots for {email} ({type(exc).__name__})."
            ) from exc
        bots = bot_result.data or []
        if selected_bot_id:
            bots = [
                bot
                for bot in bots
                if bot.get("id") == selected_bot_id
            ]
        if not bots:
            selector = selected_bot_id or "any bot"
            raise OrganizationError(
                f"No {selector} belonging to {email} was found in Chatty."
            )
        if not selected_bot_id and len(bots) > 1:
            raise OrganizationError(
                f"{email} owns {len(bots)} Chatty bots. Set CHATTY_BOT_ID "
                "to select one explicitly; refusing ambiguous account resolution."
            )

        bot = bots[0]
        if bot.get("user_id") != owner_auth_id:
            raise OrganizationError(
                "Resolved bot failed the organization ownership check."
            )
        return OrganizationContext(owner_user=owner, bot=bot, modules=self.modules)
