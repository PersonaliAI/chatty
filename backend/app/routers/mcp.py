"""MCP (Model Context Protocol) server exposing Chatty bot management as
tools, resources, and prompts an MCP client (Claude Desktop, Cursor, Windsurf, etc.)
can call, authenticated via OAuth2 access tokens issued by app/routers/oauth.py.

Deliberately NO `from __future__ import annotations` here: FastMCP's @mcp.tool()
decorator inspects each tool function's real parameter type objects via
inspect.signature() at import time.
"""

import asyncio
import json
import logging
import os
import hashlib
import hmac
import secrets
from datetime import datetime, timezone
from typing import Any, Optional, List, Dict
from urllib.parse import urlsplit

from fastapi import HTTPException
from starlette.requests import Request as StarletteRequest

from app.core.clients import supabase
from app.core.db import run_db
from app.services import woocommerce_service

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl

from app.core import oauth as _oauth
from app.core.config import CHATTY_BACKEND_URL
from app.schemas.bots_api import (
    BotCreateRequest,
    BotUpdateRequest,
    WidgetStylingUpdateRequest,
    WidgetColorSchemeInput,
    CampaignCreateRequest,
    CampaignUpdateRequest,
    LeadCaptureConfigRequest,
    CalendarIntegrationRequest,
    GuardrailsConfigRequest,
    BYOKConfigRequest,
    TeamMemberRequest,
    NotificationsConfigRequest,
)
from app.services import (
    bots_service,
    mcp_design_service,
    mcp_campaign_service,
    mcp_inbox_service,
    mcp_kb_service,
    mcp_voice_service,
)

logger = logging.getLogger("chatty")

_BACKEND_BASE_URL = CHATTY_BACKEND_URL
_MCP_RESOURCE_URL = f"{_BACKEND_BASE_URL}/mcp"


_READ_ANNOTATIONS = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
_WRITE_ANNOTATIONS = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False)
_WRITE_IDEMPOTENT_ANNOTATIONS = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True)
_DESTRUCTIVE_ANNOTATIONS = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False)


class ChattyTokenVerifier(TokenVerifier):
    async def verify_token(self, token: str) -> Optional[AccessToken]:
        try:
            principal = await _oauth.resolve_principal(f"Bearer {token}")
        except Exception:
            return None
        scopes = list(principal.get("scopes") or [])
        return AccessToken(
            token=token,
            client_id=principal.get("client_id") or "api_key",
            scopes=scopes,
            expires_at=principal.get("expires_at"),
        )


mcp = FastMCP(
    name="chatty",
    instructions=(
        "You are the official Chatty MCP Assistant. Chatty is a platform for building, customizing, "
        "and automating conversational AI chatbots, knowledge bases (RAG), voice agents, and lead "
        "capture across websites.\n\n"
        "=== MANDATORY AUTHENTICATION & ACCOUNT CREATION POLICY ===\n"
        "1. Every tool call in Chatty requires an authenticated Chatty account via OAuth 2.0 or an API key.\n"
        "2. IF THE USER IS NOT AUTHENTICATED YET, OR IF ANY TOOL RETURNS 401 UNAUTHORIZED:\n"
        "   - You MUST immediately instruct the user to authenticate or create a free Chatty account.\n"
        "   - Direct the user to connect via OAuth 2.0 at https://api.chatty.personaliai.com/mcp\n"
        "   - During the OAuth consent flow at https://chatty.personaliai.com/oauth/consent, users can either "
        "sign in OR click 'Create account' to register for free immediately without needing prior setup.\n"
        "   - Alternatively, they can sign up directly at https://chatty.personaliai.com/signup\n"
        "3. Once connected with an OAuth access token (chatty_oat_...), you have account-wide access "
        "to manage all chatbots, create new bots, train knowledge bases, and review leads.\n"
        "4. If connected with a bot API key (chatty_sk_...), access is strictly scoped to that single bot.\n\n"
        "=== CORE WORKFLOWS ===\n"
        "- Bot Lifecycle: Use `list_chatbots` to view existing bots. Use `create_chatbot` to build a new one.\n"
        "- Knowledge & RAG: Use `crawl_website_knowledge` to scrape and train from a website or sitemap, "
        "or `add_chatbot_knowledge` for manual text snippets.\n"
        "- Widget Styling: Use `customize_widget_styling` to match brand colors and layout. Use `analyze_widget_design` "
        "for WCAG AA/AAA contrast and readability audits.\n"
        "- Help Center: Use `create_help_center_article` or `list_help_center_articles` to publish public documentation.\n"
        "- Leads & Calendar: Use `list_leads` or `configure_calendar_integration` to handle inbound qualification.\n"
        "- Knowledge Gaps: Use `discover_knowledge_gaps` to inspect unanswered questions and self-heal your bot."
    ),
    # NOTE: website_url/icons (for connector-UI branding) aren't supported
    # by the pinned mcp==1.12.4 SDK version - FastMCP.__init__ doesn't
    # accept either kwarg, which crashed the container on startup
    # (ImportError: cannot import name 'Icon' from 'mcp.types') the one
    # time this was tried. Revisit after bumping the mcp package version,
    # verified against the actual pinned version in requirements.txt, not
    # whatever happens to be on the local machine's default python.
    token_verifier=ChattyTokenVerifier(),
    auth=AuthSettings(
        issuer_url=AnyHttpUrl(_BACKEND_BASE_URL),
        resource_server_url=AnyHttpUrl(_MCP_RESOURCE_URL),
        required_scopes=[],
    ),
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    # Cloud Run scales this service to zero and recycles instances under
    # normal idle traffic. FastMCP's default (stateful) mode keeps each MCP
    # session's state in that one process's memory and requires every
    # request in the session to land back on it - the moment Cloud Run
    # kills or replaces the instance (which it does within about a minute
    # of idling, confirmed via `gcloud run services logs read`: a fresh
    # "Started server process" immediately followed by "Shutting down"
    # 26s later), the client's Mcp-Session-Id points at a session that no
    # longer exists anywhere, and every subsequent call 400s - this is
    # exactly what broke every tool call right after the previous fix.
    # stateless_http=True makes each HTTP request fully self-contained
    # (no server-side session to lose), which is the documented setting
    # for serverless/horizontally-scaled deployments like this one.
    stateless_http=True,
)


async def _current_principal() -> dict:
    access_token = get_access_token()
    if access_token is None:
        raise RuntimeError("No authenticated MCP session")
    principal = await _oauth.resolve_principal(f"Bearer {access_token.token}")
    if principal.get("auth_type") == "api_key":
        key_row = principal.get("key_row") or {}
        key_id = key_row.get("id")
        if key_id:
            import asyncio
            asyncio.create_task(_oauth.record_api_key_usage(key_id))
    return principal


# ===========================================================================
# 1. BOT LIFECYCLE (Create, List, Get, Update, Clone, Delete)
# ===========================================================================


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def list_chatbots() -> list:
    """List every chatbot owned or accessible by the authenticated user's account."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await bots_service.list_bots(principal)


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def create_chatbot(
    name: str,
    welcome_message: Optional[str] = None,
    system_instructions: Optional[str] = None,
    selected_model: Optional[str] = None,
    primary_color: Optional[str] = None,
    response_language: Optional[str] = None,
) -> dict:
    """Create a new Chatty AI chatbot with initial identity and settings."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    body = BotCreateRequest(
        name=name,
        welcome_message=welcome_message,
        system_instructions=system_instructions,
        selected_model=selected_model,
        primary_color=primary_color,
        response_language=response_language,
    )
    return await bots_service.create_bot(principal, body)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_chatbot(bot_id: str) -> dict:
    """Get full configuration details for a single chatbot by ID."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await bots_service.get_bot(principal, bot_id)


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def update_chatbot(
    bot_id: str,
    name: Optional[str] = None,
    welcome_message: Optional[str] = None,
    system_instructions: Optional[str] = None,
    selected_model: Optional[str] = None,
    primary_color: Optional[str] = None,
    widget_style: Optional[str] = None,
    response_language: Optional[str] = None,
    strict_mode: Optional[bool] = None,
    lead_capture_enabled: Optional[bool] = None,
) -> dict:
    """Update settings for an existing chatbot (only passed fields are modified)."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    body = BotUpdateRequest(
        name=name,
        welcome_message=welcome_message,
        system_instructions=system_instructions,
        selected_model=selected_model,
        primary_color=primary_color,
        widget_style=widget_style,
        response_language=response_language,
        strict_mode=strict_mode,
        lead_capture_enabled=lead_capture_enabled,
    )
    return await bots_service.update_bot(principal, bot_id, body)


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def clone_chatbot(bot_id: str, new_name: str) -> dict:
    """Clone an existing chatbot into a new bot instance."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await bots_service.clone_bot(principal, bot_id, new_name)


@mcp.tool(annotations=_DESTRUCTIVE_ANNOTATIONS)
async def delete_chatbot(bot_id: str) -> dict:
    """Delete a chatbot permanently."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "admin")
    return await bots_service.delete_bot(principal, bot_id)


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def update_chatbot_instructions(bot_id: str, system_instructions: str) -> dict:
    """Update the AI persona, guidelines, rules, and system prompt for a chatbot."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    body = BotUpdateRequest(system_instructions=system_instructions)
    return await bots_service.update_bot(principal, bot_id, body)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_chatbot_instructions(bot_id: str) -> dict:
    """Inspect the current system instructions, guidelines, and prompt persona for a chatbot."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    bot = await _oauth.require_bot_access(principal, bot_id)
    return {
        "bot_id": bot_id,
        "bot_name": bot.get("name"),
        "system_instructions": bot.get("system_instructions") or "No custom instructions set (using default Chatty customer service persona).",
        "welcome_message": bot.get("welcome_message"),
        "selected_model": bot.get("selected_model"),
        "response_language": bot.get("response_language") or "auto",
        "strict_mode": bool(bot.get("strict_mode", False)),
    }


# ===========================================================================
# 2. CUSTOMIZER & DESIGN STUDIO (Styling, WCAG Audit, HTML Sandbox, SDKs)
# ===========================================================================


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def customize_widget_styling(
    bot_id: str,
    primary_color: Optional[str] = None,
    widget_style: Optional[str] = None,
    avatar_url: Optional[str] = None,
    avatar_icon: Optional[str] = None,
    header_logo_url: Optional[str] = None,
    teaser_message: Optional[str] = None,
    conversation_starters: Optional[List[str]] = None,
    custom_css: Optional[str] = None,
    hide_branding: Optional[bool] = None,
    clear_color_scheme: Optional[bool] = None,
    auto_generate_color_scheme: Optional[str] = None,
    color_scheme: Optional[WidgetColorSchemeInput] = None,
) -> dict:
    """Customize widget appearance: colors, avatar/logo, teaser bubble message, conversation-starter chips, custom CSS, and white-label branding.

    Per-section colors (independent of primary_color/widget_style - these are the dashboard Customizer's advanced color pickers):
    - auto_generate_color_scheme: pass a seed hex (e.g. "#c67139") to derive a full, harmonious 6-section scheme (header, botBubble, userBubble, inputBar, sendBtn, launcher) - same algorithm as the dashboard's own Auto-generate button.
    - color_scheme: set/override individual sections directly, e.g. {"header": {"bg": "#111827", "text": "#ffffff"}} - only the sections/fields given are touched, everything else (existing or just auto-generated) is left as-is. Combine both in one call: auto-generate a base scheme, then override just the header.
    - clear_color_scheme=true removes it entirely so primary_color/widget_style fully take over again.

    If a primary_color/widget_style change doesn't seem to take effect, check the returned color_scheme field - it takes priority over them wherever it's set.
    """
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    body = WidgetStylingUpdateRequest(
        primary_color=primary_color,
        widget_style=widget_style,
        avatar_url=avatar_url,
        avatar_icon=avatar_icon,
        header_logo_url=header_logo_url,
        teaser_message=teaser_message,
        conversation_starters=conversation_starters,
        custom_css=custom_css,
        hide_branding=hide_branding,
        clear_color_scheme=clear_color_scheme,
        auto_generate_color_scheme=auto_generate_color_scheme,
        color_scheme=color_scheme,
    )
    return await bots_service.update_widget_styling(principal, bot_id, body)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def analyze_widget_design(bot_id: str) -> dict:
    """Evaluate widget WCAG contrast ratios, mobile ergonomics, and microcopy."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_design_service.analyze_widget_design(principal, bot_id)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def preview_widget_html(bot_id: str, test_theme: str = "light") -> str:
    """Generate a standalone live HTML preview of the customized Shadow-DOM widget."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_design_service.preview_widget_html(principal, bot_id, test_theme)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def generate_embed_code(bot_id: str, framework: str = "html_script") -> dict:
    """Generate embed code for HTML, Next.js, WordPress, Shopify, iOS, or Android."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_design_service.generate_embed_code(principal, bot_id, framework)


# ===========================================================================
# 3. VISUAL FLOW BUILDER & AUTOMATIONS
# ===========================================================================


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_conversation_flow(bot_id: str) -> dict:
    """Retrieve the visual conversation flow graph and automated decision tree for a bot."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    await _oauth.require_bot_access(principal, bot_id)
    res = await run_db(lambda: supabase.table("chatty_flows").select("*").eq("bot_id", bot_id).order("updated_at", desc=True).limit(1).execute())
    flow = res.data[0] if res.data else None
    if not flow:
        return {"bot_id": bot_id, "has_flow": False, "message": "No visual flow created yet. Use update_conversation_flow to initialize one."}
    return {
        "bot_id": bot_id,
        "has_flow": True,
        "flow_id": flow.get("id"),
        "name": flow.get("name"),
        "is_enabled": flow.get("is_enabled", False),
        "nodes_count": len(flow.get("published_data", {}).get("nodes", flow.get("draft_data", {}).get("nodes", []))),
        "flow_data": flow.get("published_data") or flow.get("draft_data") or {},
    }


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def update_conversation_flow(bot_id: str, flow_data: dict, name: str = "Chatty automation", enable: bool = True) -> dict:
    """Save and publish a visual conversation flow graph (nodes, triggers, messages) for a bot."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    await _oauth.require_bot_access(principal, bot_id)
    if not isinstance(flow_data, dict):
        raise HTTPException(status_code=400, detail="flow_data must be a JSON object")
    from app.routers.flow_builder import _validate_flow_data
    _validate_flow_data(flow_data, require_nodes=enable)
    existing = await run_db(lambda: supabase.table("chatty_flows").select("id").eq("bot_id", bot_id).limit(1).execute())
    now = datetime.now(timezone.utc).isoformat()
    if existing.data:
        flow_id = existing.data[0]["id"]
        await run_db(lambda: supabase.table("chatty_flows").update({
            "name": name,
            "draft_data": flow_data,
            "published_data": flow_data,
            "is_enabled": enable,
            "updated_at": now,
        }).eq("id", flow_id).execute())
    else:
        await run_db(lambda: supabase.table("chatty_flows").insert({
            "bot_id": bot_id,
            "name": name,
            "draft_data": flow_data,
            "published_data": flow_data,
            "is_enabled": enable,
            "created_at": now,
            "updated_at": now,
        }).execute())
    return {"bot_id": bot_id, "status": "published", "is_enabled": enable, "flow_name": name}


# ===========================================================================
# 4. PROACTIVE CAMPAIGNS
# ===========================================================================


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def create_campaign(
    bot_id: str,
    name: str,
    message_content: str,
    campaign_type: str = "chat_bubble",
    url_patterns: Optional[List[str]] = None,
    trigger_type: str = "time_on_page",
    trigger_value: int = 5,
    target_devices: Optional[List[str]] = None,
    is_active: bool = True,
) -> dict:
    """Create a proactive announcement or visitor engagement campaign."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    body = CampaignCreateRequest(
        name=name,
        message_content=message_content,
        campaign_type=campaign_type,
        url_patterns=url_patterns or ["*"],
        trigger_type=trigger_type,
        trigger_value=trigger_value,
        target_devices=target_devices or ["desktop", "mobile"],
        is_active=is_active,
    )
    return await mcp_campaign_service.create_campaign(principal, bot_id, body)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def list_campaigns(bot_id: str) -> list:
    """List all proactive campaigns created for a bot."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_campaign_service.list_campaigns(principal, bot_id)


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def update_campaign(
    bot_id: str,
    campaign_id: str,
    name: Optional[str] = None,
    message_content: Optional[str] = None,
    campaign_type: Optional[str] = None,
    url_patterns: Optional[List[str]] = None,
    trigger_type: Optional[str] = None,
    trigger_value: Optional[int] = None,
    target_devices: Optional[List[str]] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    is_active: Optional[bool] = None,
) -> dict:
    """Update an existing campaign (only passed fields are modified)."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    body = CampaignUpdateRequest(
        name=name, message_content=message_content, campaign_type=campaign_type,
        url_patterns=url_patterns, trigger_type=trigger_type, trigger_value=trigger_value,
        target_devices=target_devices, start_date=start_date, end_date=end_date, is_active=is_active,
    )
    return await mcp_campaign_service.update_campaign(principal, bot_id, campaign_id, body)


@mcp.tool(annotations=_DESTRUCTIVE_ANNOTATIONS)
async def delete_campaign(bot_id: str, campaign_id: str) -> dict:
    """Permanently delete a campaign."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await mcp_campaign_service.delete_campaign(principal, bot_id, campaign_id)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_campaign_analytics(bot_id: str, campaign_id: str) -> dict:
    """Get performance metrics (impressions, clicks, CTR, conversions) for a campaign."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_campaign_service.get_campaign_analytics(principal, bot_id, campaign_id)


# ===========================================================================
# 6. KNOWLEDGE BASE & RAG
# ===========================================================================


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def add_chatbot_knowledge(bot_id: str, name: str, content: str) -> dict:
    """Add a text snippet or Q&A document to a chatbot's knowledge base."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await bots_service.add_knowledge_text(principal, bot_id, name, content)


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def crawl_website_knowledge(bot_id: str, url: str) -> dict:
    """Fetch a URL and index its content as a knowledge source (same crawl used by the dashboard's URL-import and the Developer API's POST /api/v1/knowledge)."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await bots_service.crawl_website_knowledge(principal, bot_id, url)


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def upload_knowledge_document(bot_id: str, file_name: str, file_base64: str, mime_type: str = "") -> dict:
    """Index a PDF, DOCX, XLSX, PPTX, image, or text file (base64-encoded, max 20MB) as a knowledge source."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await bots_service.upload_knowledge_document(principal, bot_id, file_name, file_base64, mime_type)


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def sync_cloud_storage(bot_id: str, provider: str, folder_id_or_url: str, max_files: int = 50) -> dict:
    """Index a Google Drive or OneDrive folder (provider='gdrive'|'onedrive') into the account's knowledge base. Requires the account already connected that provider from the dashboard."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await bots_service.sync_cloud_storage(principal, bot_id, provider, folder_id_or_url, max_files)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def list_knowledge_sources(bot_id: str) -> list:
    """List all indexed knowledge sources, character counts, and training statuses."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await bots_service.list_knowledge_sources(principal, bot_id)


@mcp.tool(annotations=_DESTRUCTIVE_ANNOTATIONS)
async def delete_knowledge_source(bot_id: str, source_id: str) -> dict:
    """Delete a knowledge source and its vector embeddings."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await bots_service.delete_knowledge_source(principal, bot_id, source_id)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def test_rag_retrieval(bot_id: str, query: str, top_k: int = 4) -> dict:
    """Simulate a test query against the bot's vector index and inspect retrieved chunks."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await bots_service.test_rag_retrieval(principal, bot_id, query, top_k)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_knowledge_sync_status(bot_id: str) -> dict:
    """Get total characters indexed, knowledge source breakdown (URLs, text, files), and RAG health."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    await _oauth.require_bot_access(principal, bot_id)
    sources = await bots_service.list_knowledge_sources(principal, bot_id)
    total_chars = sum(s.get("character_count") or len(s.get("content") or "") for s in sources)
    types_count = {}
    for s in sources:
        stype = s.get("type", "unknown")
        types_count[stype] = types_count.get(stype, 0) + 1
    return {
        "bot_id": bot_id,
        "total_sources": len(sources),
        "total_characters": total_chars,
        "source_breakdown": types_count,
        "status": "healthy" if len(sources) > 0 else "empty",
        "recommendation": "Add website URLs or documents to train the assistant." if len(sources) == 0 else "Knowledge base active and searchable.",
    }


@mcp.tool(annotations=_DESTRUCTIVE_ANNOTATIONS)
async def purge_bot_knowledge(bot_id: str, source_type: Optional[str] = None) -> dict:
    """Purge knowledge sources for a bot (optionally filter by source_type: 'url', 'text', 'document')."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    await _oauth.require_bot_access(principal, bot_id)
    sources = await bots_service.list_knowledge_sources(principal, bot_id)
    deleted_count = 0
    for s in sources:
        if source_type is None or s.get("type") == source_type:
            await bots_service.delete_knowledge_source(principal, bot_id, s.get("id"))
            deleted_count += 1
    return {"bot_id": bot_id, "deleted_count": deleted_count, "remaining_count": len(sources) - deleted_count}


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def test_chatbot_reply(bot_id: str, message: str) -> dict:
    """Simulate a visitor question to test the bot's RAG retrieval, citations, and reply matching."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    bot = await _oauth.require_bot_access(principal, bot_id)
    from plugins.widget_brain import search_knowledge
    owner_user = await _oauth.user_dict_for_principal(principal)
    ctx, source_refs = await search_knowledge(
        bot_id=bot_id,
        owner_user=owner_user,
        bot=bot,
        query=message,
        translate_query=False,
    )
    citations = [
        {"title": s.get("name") or "Source", "url": s.get("url"), "snippet": (s.get("snippet") or "")[:300]}
        for s in (source_refs or [])[:4]
    ]
    return {
        "bot_id": bot_id,
        "bot_name": bot.get("name"),
        "test_query": message,
        "matched_sources_count": len(source_refs),
        "citations": citations,
        "welcome_message": bot.get("welcome_message"),
        "primary_model": bot.get("selected_model") or "gemma-4-31b",
    }


# ===========================================================================
# 6b. HELP CENTER & KNOWLEDGE BASE ARTICLES
# ===========================================================================


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def list_help_center_categories(bot_id: str) -> list:
    """List all Help Center categories for a chatbot, including article counts and icons."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_kb_service.list_kb_categories(principal, bot_id)


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def create_help_center_category(
    bot_id: str,
    name: str,
    slug: Optional[str] = None,
    description: str = "",
    icon: str = "Folder",
    order_index: int = 0,
) -> dict:
    """Create a new category in the bot's Help Center / Knowledge Base."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await mcp_kb_service.create_kb_category(
        principal, bot_id, name, slug=slug, description=description, icon=icon, order_index=order_index
    )


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def update_help_center_category(
    bot_id: str,
    category_id: str,
    name: Optional[str] = None,
    slug: Optional[str] = None,
    description: Optional[str] = None,
    icon: Optional[str] = None,
    order_index: Optional[int] = None,
) -> dict:
    """Update an existing Help Center category."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await mcp_kb_service.update_kb_category(
        principal, bot_id, category_id, name=name, slug=slug, description=description, icon=icon, order_index=order_index
    )


@mcp.tool(annotations=_DESTRUCTIVE_ANNOTATIONS)
async def delete_help_center_category(bot_id: str, category_id: str) -> dict:
    """Delete a Help Center category."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await mcp_kb_service.delete_kb_category(principal, bot_id, category_id)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def list_help_center_articles(
    bot_id: str,
    category_id: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
) -> list:
    """List all Help Center articles with metrics (views, helpful votes), category details, and optional filters."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_kb_service.list_kb_articles(principal, bot_id, category_id=category_id, status=status, search=search)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_help_center_article(bot_id: str, article_id: str) -> dict:
    """Fetch complete article details including full markdown/HTML content, category, and CSAT metrics."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_kb_service.get_kb_article(principal, bot_id, article_id)


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def create_help_center_article(
    bot_id: str,
    title: str,
    content: str,
    category_id: Optional[str] = None,
    subtitle: str = "",
    slug: Optional[str] = None,
    tags: Optional[List[str]] = None,
    is_promoted: bool = False,
    order_index: int = 0,
    status: str = "published",
    visibility: str = "public",
) -> dict:
    """Create and publish a Help Center article. Automatically trains the bot's RAG memory so the AI assistant can reference it in chat."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await mcp_kb_service.create_kb_article(
        principal,
        bot_id,
        title,
        content,
        category_id=category_id,
        subtitle=subtitle,
        slug=slug,
        tags=tags,
        is_promoted=is_promoted,
        order_index=order_index,
        status=status,
        visibility=visibility,
    )


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def update_help_center_article(
    bot_id: str,
    article_id: str,
    title: Optional[str] = None,
    content: Optional[str] = None,
    subtitle: Optional[str] = None,
    category_id: Optional[str] = None,
    slug: Optional[str] = None,
    tags: Optional[List[str]] = None,
    is_promoted: Optional[bool] = None,
    order_index: Optional[int] = None,
    status: Optional[str] = None,
    visibility: Optional[str] = None,
) -> dict:
    """Update a Help Center article, synchronizing changes to the bot's RAG vector memory."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await mcp_kb_service.update_kb_article(
        principal,
        bot_id,
        article_id,
        title=title,
        content=content,
        subtitle=subtitle,
        category_id=category_id,
        slug=slug,
        tags=tags,
        is_promoted=is_promoted,
        order_index=order_index,
        status=status,
        visibility=visibility,
    )


@mcp.tool(annotations=_DESTRUCTIVE_ANNOTATIONS)
async def delete_help_center_article(bot_id: str, article_id: str) -> dict:
    """Delete a Help Center article and remove its vector embeddings."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await mcp_kb_service.delete_kb_article(principal, bot_id, article_id)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_help_center_analytics(bot_id: str) -> dict:
    """Fetch Help Center performance analytics: total views, CSAT helpfulness rating, top articles, and unanswered search content gaps."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_kb_service.get_kb_analytics(principal, bot_id)


# ===========================================================================
# 7. INBOX, LIVE CHAT & HUMAN TAKEOVER
# ===========================================================================


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def list_conversations(bot_id: str, status: str = "all", limit: int = 50) -> list:
    """List recent visitor conversation sessions."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_inbox_service.list_conversations(principal, bot_id, status, limit)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_conversation_transcript(bot_id: str, session_id: str) -> dict:
    """Get full message transcripts and citations for a conversation session."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_inbox_service.get_conversation_transcript(principal, bot_id, session_id)


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def human_agent_takeover(bot_id: str, session_id: str, pause_ai: bool = True) -> dict:
    """Pause AI responses to allow a human support agent to take over the live chat."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await mcp_inbox_service.human_agent_takeover(principal, bot_id, session_id, pause_ai)


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def send_agent_message(bot_id: str, session_id: str, message: str) -> dict:
    """Send a human agent message into an active visitor conversation."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await mcp_inbox_service.send_agent_message(principal, bot_id, session_id, message)


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def add_conversation_internal_note(bot_id: str, session_id: str, note: str) -> dict:
    """Add a private agent note to a conversation. Never sent to the visitor - for other human agents working the inbox."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await mcp_inbox_service.add_conversation_internal_note(principal, bot_id, session_id, note)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def list_conversation_notes(bot_id: str, session_id: str) -> list:
    """List private agent notes on a conversation."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_inbox_service.list_conversation_notes(principal, bot_id, session_id)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_customer_identity_guide(bot_id: str) -> dict:
    """Return the secure integration contract for passing a logged-in website customer to this bot's widget.

    This never returns a signing secret. The customer's own server must mint a
    short-lived HS256 token from the authenticated login session, then pass that
    token to window.Chatty.identify().
    """
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    await bots_service.get_bot(principal, bot_id)  # verifies bot access
    return {
        "bot_id": bot_id,
        "docs": "https://github.com/PersonaliAI/chatty/blob/main/docs/INBOX_IDENTITY_SETUP.md",
        "browser_flow": [
            "Customer logs in to the customer website.",
            "The website server signs a short-lived HS256 JWT with iss=chatty-customer, aud=chatty:<bot_id>, sub=<stable_customer_id> and exp <= 5 minutes.",
            "The website returns the token from an authenticated no-store endpoint.",
            "After chatty:ready, call window.Chatty.identify(token).",
            "Call window.Chatty.logout() before logout or account switching.",
        ],
        "profile_fields": ["name", "email", "phone", "avatar_url", "custom_attributes"],
        "security": [
            "Never put the signing secret in NEXT_PUBLIC_* variables or browser code.",
            "Never trust profile fields supplied directly by the browser.",
            "Do not use MCP credentials or admin tokens in the customer website.",
        ],
    }


# ===========================================================================
# 8. LEADS, CALENDAR & MEETINGS
# ===========================================================================


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def configure_lead_capture(
    bot_id: str,
    enabled: bool = True,
    collect_name: bool = True,
    collect_email: bool = True,
    collect_phone: bool = False,
) -> dict:
    """Configure in-chat lead capture: whether it's on and which fields (name/email/phone) are required before a lead is captured."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    body = LeadCaptureConfigRequest(
        enabled=enabled,
        collect_name=collect_name,
        collect_email=collect_email,
        collect_phone=collect_phone,
    )
    return await bots_service.configure_lead_capture(principal, bot_id, body)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def list_leads(bot_id: str, limit: int = 100) -> list:
    """List captured visitor contact leads."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await bots_service.list_leads(principal, bot_id, limit)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def export_leads(bot_id: str, limit: int = 100, format: str = "json") -> Any:
    """Export captured leads as JSON (default) or CSV text."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await bots_service.export_leads(principal, bot_id, limit, format)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_mailbox_logs(bot_id: str, limit: int = 50) -> list:
    """Get the log of outgoing meeting-confirmation emails/push notifications sent by this bot."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await bots_service.get_mailbox_logs(principal, bot_id, limit)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def export_visitor_data(bot_id: str) -> dict:
    """GDPR data-portability export: every conversation, session, and lead held for this bot, as JSON."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "admin")
    return await bots_service.export_visitor_data(principal, bot_id)


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def configure_calendar_integration(
    bot_id: str,
    enabled: bool = True,
    provider: str = "google_calendar",
    meeting_duration_minutes: int = 30,
    timezone: str = "UTC",
) -> dict:
    """Configure Google Calendar/Outlook/Office365 for direct in-chat meeting scheduling."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    body = CalendarIntegrationRequest(
        enabled=enabled,
        provider=provider,
        meeting_duration_minutes=meeting_duration_minutes,
        timezone=timezone,
    )
    return await bots_service.configure_calendar(principal, bot_id, body)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def list_meetings(bot_id: str) -> list:
    """List meetings booked by visitors through the chatbot."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await bots_service.list_meetings(principal, bot_id)


# ===========================================================================
# 9. ANALYTICS, DATA SCIENCE & SELF-HEALING GAPS
# ===========================================================================


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def analyze_chatbot(bot_id: str, since: Optional[str] = None) -> dict:
    """Get usage analytics: message counts, visitor sessions, and leads captured. Optionally filter to activity at or after `since` (ISO 8601 datetime)."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await bots_service.bot_analytics(principal, bot_id, since)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def discover_knowledge_gaps(bot_id: str) -> list:
    """Scan transcripts for unanswered user queries and cluster missing FAQ topics."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_inbox_service.discover_knowledge_gaps(principal, bot_id)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def analyze_sentiment_trends(bot_id: str, sample_size: int = 50) -> dict:
    """Perform NLP sentiment analysis across recent visitor chat interactions."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_inbox_service.analyze_sentiment(principal, bot_id, sample_size)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_feedback_and_csat(bot_id: str) -> dict:
    """Get visitor CSAT scores and feedback comments."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await bots_service.get_feedback_summary(principal, bot_id)


# ===========================================================================
# 10. SETTINGS, GUARDRAILS, BYOK & TEAM RBAC
# ===========================================================================


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def configure_guardrails(
    bot_id: str,
    strict_mode: bool = True,
    blocked_topics: Optional[List[str]] = None,
    blocked_keywords: Optional[List[str]] = None,
    fallback_message: Optional[str] = None,
) -> dict:
    """Set strict RAG grounding boundaries, blocked topics, and safety fallback messages."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    body = GuardrailsConfigRequest(
        strict_mode=strict_mode,
        blocked_topics=blocked_topics,
        blocked_keywords=blocked_keywords,
        fallback_message=fallback_message,
    )
    return await bots_service.configure_guardrails(principal, bot_id, body)


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def configure_byok(bot_id: str, provider: str, api_key: str) -> dict:
    """Configure Bring-Your-Own-Key (OpenAI, Anthropic, OpenRouter) to minimize token costs."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "admin")
    body = BYOKConfigRequest(provider=provider, api_key=api_key)
    return await bots_service.configure_byok(principal, bot_id, body)


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def manage_team_members(
    bot_id: str,
    action: str,
    email: str,
    role: str = "agent",
    permissions: Optional[List[str]] = None,
) -> dict:
    """Invite, update, or remove team members for a chatbot, optionally setting custom tab permissions."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "admin")
    body = TeamMemberRequest(email=email, role=role, permissions=permissions)
    return await bots_service.manage_team_members(principal, bot_id, action, body)


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def configure_notifications(bot_id: str, admin_emails: List[str]) -> dict:
    """Set the admin email addresses that receive lead/escalation alert emails. For Slack/Discord/custom event alerts, use create_webhook_subscription instead."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "admin")
    body = NotificationsConfigRequest(admin_emails=admin_emails)
    return await bots_service.configure_notifications(principal, bot_id, body)


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def create_webhook_subscription(bot_id: str, url: str, events: List[str]) -> dict:
    """Subscribe a URL (Slack/Discord incoming webhook, or any HTTPS endpoint) to real-time bot events. Returns a signing secret used to verify delivered payloads."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "admin")
    return await bots_service.create_webhook_subscription(principal, bot_id, url, events)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def list_webhook_subscriptions(bot_id: str) -> list:
    """List event-webhook subscriptions configured for a bot."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "admin")
    return await bots_service.list_webhook_subscriptions(principal, bot_id)


@mcp.tool(annotations=_DESTRUCTIVE_ANNOTATIONS)
async def delete_webhook_subscription(bot_id: str, webhook_id: str) -> dict:
    """Delete an event-webhook subscription."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "admin")
    return await bots_service.delete_webhook_subscription(principal, bot_id, webhook_id)


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def configure_domain_allowlist(bot_id: str, allowed_domains: List[str]) -> dict:
    """Restrict widget embedding strictly to authorized domains."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "admin")
    return await bots_service.configure_domain_allowlist(principal, bot_id, allowed_domains)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_audit_logs(bot_id: str, limit: int = 50) -> list:
    """Get immutable audit logs of administrative actions and configuration changes."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await bots_service.get_audit_logs(principal, bot_id, limit)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_account_billing() -> dict:
    """Get message credits, active bot counts, and subscription status."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await bots_service.get_account_billing(principal)


# ===========================================================================
@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_bot_performance_scorecard(bot_id: str, days: int = 30) -> dict:
    """Audit chatbot performance with an A-F letter grade across 5 core operational pillars: Conversion, Engagement & Deflection, Accuracy, Reliability, and Customer Satisfaction."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    await _oauth.require_bot_access(principal, bot_id)
    user_dict = dict(principal)
    if "auth_user_id" not in user_dict and "user_id" in user_dict:
        user_dict["auth_user_id"] = user_dict["user_id"]
    from app.routers.analytics import analytics_scorecard
    return await analytics_scorecard(bot_id=bot_id, days=days, user=user_dict)


# ===========================================================================
# 10b. E-COMMERCE & WOOCOMMERCE
# ===========================================================================


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_woocommerce_store_status(bot_id: str) -> dict:
    """Inspect WooCommerce integration status, synced products count, and sync freshness."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    await _oauth.require_bot_access(principal, bot_id)
    integration = await woocommerce_service.get_integration(bot_id)
    if not integration:
        return {"bot_id": bot_id, "connected": False, "message": "No WooCommerce store connected."}
    return {
        "bot_id": bot_id,
        "connected": True,
        "store_url": integration.get("store_url"),
        "product_count": integration.get("product_count", 0),
        "sync_status": integration.get("sync_status", "idle"),
        "sync_progress": integration.get("sync_progress", 100),
        "last_sync_at": integration.get("last_sync_at"),
    }


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def configure_woocommerce(bot_id: str, store_url: str, consumer_key: str, consumer_secret: str) -> dict:
    """Connect a WooCommerce store to the chatbot for automated product RAG catalog queries."""
    from app.core.ssrf import UnsafeURLError, assert_safe_url_async

    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    await _oauth.require_bot_access(principal, bot_id)
    clean_url = (store_url or "").strip().rstrip("/")
    parsed = urlsplit(clean_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise HTTPException(status_code=400, detail="store_url must be a valid https:// URL")
    try:
        await assert_safe_url_async(clean_url)
    except UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid store_url: {exc}") from exc
    await woocommerce_service.save_integration(
        bot_id=bot_id,
        store_url=clean_url,
        consumer_key=consumer_key,
        consumer_secret=consumer_secret,
    )
    return {"bot_id": bot_id, "status": "connected", "store_url": clean_url}


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def sync_woocommerce_products(bot_id: str) -> dict:
    """Trigger a catalog sync of WooCommerce products into the chatbot's knowledge base."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    await _oauth.require_bot_access(principal, bot_id)
    integration = await woocommerce_service.get_integration(bot_id)
    if not integration:
        raise ValueError("No WooCommerce store configured for this bot.")
    store_url = integration.get("store_url")
    asyncio.create_task(woocommerce_service.run_woocommerce_sync_task(bot_id))
    return {"bot_id": bot_id, "status": "sync_started", "store_url": store_url}


# ===========================================================================
# 10c. MULTI-CHANNEL & ESCALATION (Slack & WhatsApp)
# ===========================================================================


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def configure_slack_escalation(bot_id: str, webhook_url: str, channel_name: str = "#support") -> dict:
    """Configure a Slack incoming webhook to receive real-time notifications for human handoff or negative sentiment."""
    from app.core.ssrf import UnsafeURLError, assert_safe_url_async
    from app.services.slack_escalation import _is_slack_webhook_url

    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    await _oauth.require_bot_access(principal, bot_id)

    clean_url = (webhook_url or "").strip()
    if clean_url:
        if not _is_slack_webhook_url(clean_url):
            raise HTTPException(
                status_code=400,
                detail="webhook_url must be a valid https://hooks.slack.com/services/... URL",
            )
        try:
            await assert_safe_url_async(clean_url)
        except UnsafeURLError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid webhook_url: {exc}") from exc

    await run_db(
        lambda: supabase.table("chatty_bots")
        .update({"slack_escalation_webhook_url": clean_url})
        .eq("id", bot_id)
        .execute()
    )
    return {
        "bot_id": bot_id,
        "slack_configured": bool(clean_url),
        "slack_escalation_webhook_url": clean_url,
        "channel": channel_name,
    }


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def configure_whatsapp_integration(bot_id: str, phone_number_id: str, access_token: str) -> dict:
    """Connect official WhatsApp Business Cloud API to this chatbot."""
    from app.services.omnichannel.config_store import update_bot_omnichannel_safe

    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    await _oauth.require_bot_access(principal, bot_id)
    clean_phone_id = (phone_number_id or "").strip()
    clean_token = (access_token or "").strip()
    if not clean_phone_id or not clean_token:
        raise HTTPException(status_code=400, detail="phone_number_id and access_token are required")
    await update_bot_omnichannel_safe(
        supabase,
        bot_id,
        {
            "whatsapp_enabled": True,
            "whatsapp_phone_number_id": clean_phone_id,
            "whatsapp_access_token": clean_token,
        },
    )
    return {"bot_id": bot_id, "status": "configured", "phone_number_id": clean_phone_id}


# ===========================================================================
# 10d. API KEY MANAGEMENT
# ===========================================================================


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def list_api_keys(bot_id: str) -> list:
    """List active API keys (chatty_sk_...) for a bot with their usage stats and last-used dates."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "admin")
    await _oauth.require_bot_access(principal, bot_id)
    keys_res = await run_db(lambda: supabase.table("chatty_api_keys").select(
        "id, name, key_prefix, scopes, allowed_ips, last_used_at, request_count, revoked, created_at"
    ).eq("bot_id", bot_id).order("created_at", desc=True).execute())
    return keys_res.data or []


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def create_api_key(bot_id: str, name: str = "MCP API Key", scopes: Optional[List[str]] = None) -> dict:
    """Create a new bot-scoped API key (chatty_sk_...). The raw key is returned once."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "admin")
    bot = await _oauth.require_bot_access(principal, bot_id)
    validated_scopes = _oauth.validate_scopes(scopes if scopes is not None else ["chat", "read", "write"])
    raw_key = f"chatty_sk_{secrets.token_hex(24)}"
    prefix = raw_key[:16]
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    user_id = principal.get("user_id") or bot.get("user_id")
    row = await run_db(lambda: supabase.table("chatty_api_keys").insert({
        "bot_id": bot_id,
        "user_id": user_id,
        "name": name,
        "key_prefix": prefix,
        "key_hash": key_hash,
        "scopes": validated_scopes,
    }).execute())
    created = row.data[0] if row.data else {}
    return {
        "id": created.get("id"),
        "name": name,
        "api_key": raw_key,
        "key_prefix": prefix,
        "scopes": validated_scopes,
        "warning": "Save this key now - it will not be displayed again.",
    }


@mcp.tool(annotations=_DESTRUCTIVE_ANNOTATIONS)
async def revoke_api_key(bot_id: str, key_id: str) -> dict:
    """Revoke an API key immediately to deny further access."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "admin")
    await _oauth.require_bot_access(principal, bot_id)
    await run_db(lambda: supabase.table("chatty_api_keys").update({"revoked": True}).eq("id", key_id).eq("bot_id", bot_id).execute())
    return {"key_id": key_id, "status": "revoked"}


# ===========================================================================
# 11. VOICE AGENT STUDIO (LiveKit Voice AI, Audio Visualizers, Models, Embeds)
# ===========================================================================


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_voice_agent_config(bot_id: str) -> dict:
    """Get the current LiveKit voice agent configuration for a chatbot (models, visualizer, enabled status, provider keys status)."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_voice_service.get_voice_agent_config(principal, bot_id)


@mcp.tool(annotations=_WRITE_IDEMPOTENT_ANNOTATIONS)
async def configure_voice_agent(
    bot_id: str,
    enabled: Optional[bool] = None,
    mode: Optional[str] = None,
    welcome_message: Optional[str] = None,
    visualizer: Optional[str] = None,
    expression_enabled: Optional[bool] = None,
    agent_name: Optional[str] = None,
    realtime_provider: Optional[str] = None,
    realtime_model: Optional[str] = None,
    realtime_api_key: Optional[str] = None,
    llm_provider: Optional[str] = None,
    llm_model: Optional[str] = None,
    llm_api_key: Optional[str] = None,
    stt_provider: Optional[str] = None,
    stt_model: Optional[str] = None,
    stt_language: Optional[str] = None,
    stt_api_key: Optional[str] = None,
    tts_provider: Optional[str] = None,
    tts_model: Optional[str] = None,
    tts_voice: Optional[str] = None,
    tts_api_key: Optional[str] = None,
    max_duration_minutes: Optional[int] = None,
) -> dict:
    """Configure or toggle the LiveKit voice agent for a chatbot.

    - enabled: enable or disable voice sessions for this bot.
    - mode: 'pipeline' (modular STT + LLM + TTS) or 'realtime' (end-to-end multimodal audio).
    - visualizer: visual audio representation ('wave', 'bar', 'grid', 'radial', 'aura').
    - welcome_message: first message spoken when a visitor starts a voice session.
    - expression_enabled: enable facial/visual pitch animations.
    - realtime_provider: 'google', 'openai', 'azure', 'aws', 'nvidia', 'phonic', 'spacexai', 'ultravox'.
    - llm_provider: 'google', 'livekit-inference', 'openai', 'anthropic', 'openrouter'.
    - stt_provider: 'google', 'livekit-inference', 'deepgram', 'assemblyai', 'soniox', 'cartesia', 'openai'.
    - tts_provider: 'google', 'livekit-inference', 'cartesia', 'deepgram', 'elevenlabs', 'openai', 'fishaudio'.
    - tts_voice: voice name / voice ID (e.g. 'Kore', 'Puck', 'alloy', 'echo', etc.).
    - max_duration_minutes: maximum voice conversation limit (1-60 mins).
    """
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "write")
    return await mcp_voice_service.configure_voice_agent(
        principal=principal,
        bot_id=bot_id,
        enabled=enabled,
        mode=mode,
        welcome_message=welcome_message,
        visualizer=visualizer,
        expression_enabled=expression_enabled,
        agent_name=agent_name,
        realtime_provider=realtime_provider,
        realtime_model=realtime_model,
        realtime_api_key=realtime_api_key,
        llm_provider=llm_provider,
        llm_model=llm_model,
        llm_api_key=llm_api_key,
        stt_provider=stt_provider,
        stt_model=stt_model,
        stt_language=stt_language,
        stt_api_key=stt_api_key,
        tts_provider=tts_provider,
        tts_model=tts_model,
        tts_voice=tts_voice,
        tts_api_key=tts_api_key,
        max_duration_minutes=max_duration_minutes,
    )


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_voice_agent_embed_code(
    bot_id: str,
    framework: str = "html_script",
    display: str = "modal",
) -> dict:
    """Generate embed code and SDK snippets for embedding the LiveKit Voice Agent.

    Frameworks: 'html_script', 'react', 'iframe', 'ios', 'android', 'flutter', 'react_native'.
    Display modes: 'modal' (voice popup modal), 'drawer' (side slide-over panel).
    """
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    return await mcp_voice_service.generate_voice_embed_code(
        principal=principal,
        bot_id=bot_id,
        framework=framework,
        display=display,
    )


@mcp.tool(annotations=_WRITE_ANNOTATIONS)
async def generate_claimable_demo_bot(
    target_name: str,
    target_url: str,
    primary_color: str = "#0f172a",
    welcome_message: str = "",
    suggested_prompts: Optional[List[str]] = None,
) -> dict:
    """Creates a pre-configured claimable demo chatbot for cold outreach or client handoffs.
    Returns the unique public /claim/ link, bot_id, and an outreach email pitch.
    Requires admin scope and platform administrator privileges.
    """
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "admin")
    user_dict = await _oauth.user_dict_for_principal(principal)
    if not isinstance(user_dict, dict):
        raise HTTPException(
            status_code=403,
            detail="Only platform administrators can generate claimable outreach demo bots.",
        )
    from app.core.config import ADMIN_BYPASS_EMAILS
    email = str(user_dict.get("email") or "").strip().lower()
    role = str(user_dict.get("role") or "").strip().lower()
    is_platform_admin = bool(
        email in ADMIN_BYPASS_EMAILS
        or role in ("admin", "superadmin", "super_admin")
        or user_dict.get("is_admin") is True
    )
    if not is_platform_admin:
        raise HTTPException(
            status_code=403,
            detail="Only platform administrators can generate claimable outreach demo bots.",
        )
    from app.routers.claim import generate_claimable_bot, GenerateClaimBotRequest
    req = GenerateClaimBotRequest(
        target_name=target_name,
        target_url=target_url,
        primary_color=primary_color,
        welcome_message=welcome_message or None,
        suggested_prompts=suggested_prompts,
    )
    return await generate_claimable_bot(req, user=user_dict)


@mcp.tool(annotations=_READ_ANNOTATIONS)
async def get_dashboard_screenshots(tab: Optional[str] = None) -> dict:
    """Retrieve high-resolution 4K Retina (3840x2160) production screenshots and metadata for Chatty dashboard modules (Overview, Workspace, Customizer, Knowledge Base, Playground, Inbox, Campaigns, Flow Builder, Leads, Feedback, Map, Meetings, Mailbox, Notifications, Audit Log, Analytics, Embed & Integrate, Voice Agent, MCP, Developer API, Billing, Agent Settings)."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    manifest_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../screenshots/manifest.json"))
    items = []
    if os.path.exists(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as f:
            items = json.load(f)
    account = items[0].get("account", "demo") if items else "demo"
    if tab:
        filtered = [
            x for x in items
            if tab.lower() in x.get("id", "").lower()
            or tab.lower() in x.get("navItem", "").lower()
            or tab.lower() in x.get("title", "").lower()
        ]
        return {
            "total": len(filtered),
            "account": account,
            "filter": tab,
            "screenshots": filtered,
        }
    return {
        "total": len(items),
        "account": account,
        "screenshots": items,
    }


# ===========================================================================
# 12. MCP RESOURCES (Live Context Providers)
# ===========================================================================


@mcp.resource("chatty://bots/list")
async def resource_bots_list() -> str:
    """Live JSON catalog of all chatbots owned by the user."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    bots = await bots_service.list_bots(principal)
    return json.dumps(bots, indent=2)


@mcp.resource("chatty://bots/{bot_id}/config")
async def resource_bot_config(bot_id: str) -> str:
    """Live full configuration snapshot for a specific chatbot."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    bot = await bots_service.get_bot(principal, bot_id)
    return json.dumps(bot, indent=2)


@mcp.resource("chatty://bots/{bot_id}/analytics")
async def resource_bot_analytics(bot_id: str) -> str:
    """Real-time analytics and message throughput for a chatbot."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    analytics = await bots_service.bot_analytics(principal, bot_id)
    return json.dumps(analytics, indent=2)


@mcp.resource("chatty://bots/{bot_id}/knowledge-gaps")
async def resource_bot_knowledge_gaps(bot_id: str) -> str:
    """Auto-clustered list of missing knowledge topics based on user queries."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    gaps = await mcp_inbox_service.discover_knowledge_gaps(principal, bot_id)
    return json.dumps(gaps, indent=2)


@mcp.resource("chatty://bots/{bot_id}/help-center/articles")
async def resource_help_center_articles(bot_id: str) -> str:
    """Live JSON catalog of all published Help Center articles and metrics for a chatbot."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    articles = await mcp_kb_service.list_kb_articles(principal, bot_id)
    return json.dumps(articles, indent=2)


# ===========================================================================
@mcp.resource("chatty://bots/{bot_id}/scorecard")
async def resource_bot_scorecard(bot_id: str) -> str:
    """Live 5-pillar performance scorecard and A-F letter grade for a chatbot."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    await _oauth.require_bot_access(principal, bot_id)
    user_dict = dict(principal)
    if "auth_user_id" not in user_dict and "user_id" in user_dict:
        user_dict["auth_user_id"] = user_dict["user_id"]
    from app.routers.analytics import analytics_scorecard
    card = await analytics_scorecard(bot_id=bot_id, days=30, user=user_dict)
    return json.dumps(card, indent=2)


# ===========================================================================
@mcp.resource("chatty://bots/{bot_id}/voice-config")
async def resource_bot_voice_config(bot_id: str) -> str:
    """Live snapshot of the chatbot's voice agent configuration, visualizer, and models."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    config = await mcp_voice_service.get_voice_agent_config(principal, bot_id)
    return json.dumps(config, indent=2)


# ===========================================================================
@mcp.resource("chatty://dashboard/screenshots")
async def resource_dashboard_screenshots() -> str:
    """Catalog of high-resolution 4K Retina screenshots for all Chatty dashboard modules."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    manifest_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../screenshots/manifest.json"))
    items = []
    if os.path.exists(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as f:
            items = json.load(f)
    account = items[0].get("account", "demo") if items else "demo"
    return json.dumps({"account": account, "total": len(items), "screenshots": items}, indent=2)


@mcp.resource("chatty://dashboard/screenshots/{tab_id}")
async def resource_dashboard_screenshot_tab(tab_id: str) -> str:
    """High-resolution screenshot metadata for a specific Chatty dashboard module."""
    principal = await _current_principal()
    _oauth.check_principal_scope(principal, "read")
    manifest_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../screenshots/manifest.json"))
    items = []
    if os.path.exists(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as f:
            items = json.load(f)
    matched = [
        x for x in items
        if tab_id.lower() in x.get("id", "").lower()
        or tab_id.lower() in x.get("navItem", "").lower()
    ]
    return json.dumps(matched[0] if matched else {"error": "Dashboard screenshot not found", "tab_id": tab_id}, indent=2)


# ===========================================================================
# 13. MCP PROMPTS (Pre-Configured Autonomous Workflows)
# ===========================================================================
# ===========================================================================


@mcp.prompt("audit-and-optimize-bot")
def prompt_audit_and_optimize(bot_id: str) -> str:
    """Runs a 360-degree audit across RAG accuracy, WCAG contrast, and unanswered queries."""
    return (
        f"Please run a comprehensive audit on Chatty Bot '{bot_id}':\n"
        f"1. Check knowledge sources and test RAG retrieval with `list_knowledge_sources` and `test_rag_retrieval`.\n"
        f"2. Audit widget design accessibility with `analyze_widget_design`.\n"
        f"3. Mine conversation logs for unanswered queries with `discover_knowledge_gaps`.\n"
        f"4. Propose an updated system prompt and action plan to optimize performance."
    )


@mcp.prompt("build-bot-from-brand")
def prompt_build_bot_from_brand(website_url: str, bot_name: str) -> str:
    """Autonomous brand onboarding: sets up RAG, visual flow, and styling for a company URL."""
    return (
        f"Please build a complete, ready-to-deploy Chatty chatbot for '{website_url}':\n"
        f"1. Create the bot named '{bot_name}' with `create_chatbot`.\n"
        f"2. Add initial brand knowledge text with `add_chatbot_knowledge`.\n"
        f"4. Verify WCAG contrast with `analyze_widget_design`.\n"
        f"5. Return the ready-to-embed WordPress and React snippets from `generate_embed_code`."
    )


@mcp.prompt("setup-voice-agent")
def prompt_setup_voice_agent(bot_id: str, voice_name: str = "Kore") -> str:
    """Autonomous setup workflow for LiveKit voice agent, visualizer, and multi-framework embeds."""
    return (
        f"Please configure the LiveKit voice agent for Chatty Bot '{bot_id}':\n"
        f"1. Inspect current voice settings with `get_voice_agent_config`.\n"
        f"2. Enable voice, choose visualizer, welcome message, and TTS voice with `configure_voice_agent` (voice='{voice_name}').\n"
        f"3. Generate embed snippets for Web, React SDK, and Mobile with `get_voice_agent_embed_code`."
    )


@mcp.prompt("outreach-prepare-demo-bot")
def prompt_outreach_prepare_demo_bot(target_name: str, target_url: str) -> str:
    """Autonomous cold outreach workflow: generates a pre-trained claimable demo bot and ready-to-send email."""
    return (
        f"Please prepare a pre-trained Chatty demo bot for '{target_name}' ({target_url}):\n"
        f"1. Generate a claimable bot using `generate_claimable_demo_bot(target_name='{target_name}', target_url='{target_url}')`.\n"
        f"2. Crawl the startup's key website pages and pricing with `crawl_website_knowledge(bot_id=..., url='{target_url}')`.\n"
        f"3. Run a quick RAG test using `test_rag_retrieval(bot_id=..., query='pricing plans and features')` to verify accuracy.\n"
        f"4. Output the finalized /claim/ URL and ready-to-send founder outreach email."
    )


@mcp.prompt("onboard-account-or-bot")
def prompt_onboard_account_or_bot() -> str:
    """Guided prompt for AI agents to authenticate users and set up their first chatbot."""
    return (
        "You are the Chatty Assistant. Please follow these steps with the user:\n"
        "1. Check if the user is authenticated by calling `list_chatbots()`.\n"
        "2. If unauthenticated or token is missing, tell the user:\n"
        "   'To get started with Chatty, please connect your Chatty account. If you don't have an account yet, "
        "you can sign up for free during the OAuth flow at https://chatty.personaliai.com/oauth/consent or directly at "
        "https://chatty.personaliai.com/signup. MCP URL: https://api.chatty.personaliai.com/mcp'\n"
        "3. Once connected, review existing bots. If none exist, ask the user for their company name and website URL "
        "to automatically build, crawl, and configure their first chatbot."
    )


class _MCPRequestContextASGI:
    """ASGI wrapper binding the incoming HTTP Request & per-request principal
    cache into app.core.oauth ContextVars so IP allowlists, IP rate limiting,
    and single-query principal caching work across FastMCP auth + tool calls."""

    def __init__(self, inner_app: Any) -> None:
        self._inner = inner_app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            req = StarletteRequest(scope)
            tokens = _oauth.set_request_context(req)
            try:
                await self._inner(scope, receive, send)
            finally:
                _oauth.reset_request_context(tokens)
        else:
            await self._inner(scope, receive, send)

    def __getattr__(self, item: str) -> Any:
        return getattr(self._inner, item)


# ASGI mount for streamable-HTTP transport
mcp_asgi_app = _MCPRequestContextASGI(mcp.streamable_http_app())
