"""API Router for Enterprise Plugin & Extensibility Platform.

Exposes:
  * External Remote MCP Server registration, tool discovery, and allowlisted invocation.
  * Pluggable Channel Registry inspection, Custom Channel CRUD, and Bidirectional
    Generic Channel Inbound/Outbound API (`POST /api/v1/channels/{channel_id}/inbound`).
  * Versioned `chatty-plugin.json` manifest validation, plugin installation CRUD,
    and External Knowledge Base (RAG) query endpoint.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import logging
import secrets
from typing import Any, Literal, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core import ssrf
from app.core.clients import supabase
from app.core.crypto import encrypt_secret
from app.core.db import run_db
from app.core.deps import require_user
from app.core.permissions import verify_bot_permission
from app.services.plugin_platform import (
    ExternalMCPError,
    ExternalMCPServerConfig,
    ExternalMCPToolNotAllowedError,
    GenericWebhookChannelAdapter,
    HookExecutionError,
    PluginManifest,
    assert_manifest_urls_safe,
    call_tool,
    dispatch_hook,
    list_adapters,
    list_tools,
    query_external_kb,
    register_adapter,
    unregister_adapter,
    validate_plugin_manifest,
)

logger = logging.getLogger("chatty.routers.plugin_platform")

router = APIRouter(tags=["Plugin Platform"])


def _reject_viewer_write(role: str, action: str) -> None:
    if role == "viewer":
        raise HTTPException(
            status_code=403,
            detail=f"Read-only role 'viewer' is not permitted to {action}",
        )


async def _validate_https_ssrf(url: str, field_name: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise HTTPException(status_code=400, detail=f"{field_name} must use https://")
    try:
        await ssrf.assert_safe_url_async(cleaned)
    except ssrf.UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=f"Unsafe {field_name}: {exc}") from exc
    return cleaned


def _generate_webhook_signing_secret() -> str:
    return "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode("ascii")


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class CreateExternalMCPServerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., min_length=1, max_length=120)
    url: str = Field(..., max_length=1024)
    auth_type: Literal["none", "bearer", "api_key", "basic"] = "none"
    auth_header: str = Field(default="Authorization", min_length=1, max_length=128)
    auth_secret: Optional[str] = Field(default=None, max_length=4096)
    allowed_tools: list[str] = Field(default_factory=list)
    timeout_ms: int = Field(default=8000, ge=500, le=30000)
    enabled: bool = True


class InvokeExternalMCPToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    arguments: dict[str, Any] = Field(default_factory=dict)


class CreateCustomChannelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str = Field(..., min_length=3, max_length=48)
    name: str = Field(default="Custom Channel", min_length=1, max_length=120)
    outbound_webhook_url: str = Field(..., max_length=1024)
    capabilities: dict[str, Any] = Field(
        default_factory=lambda: {"text": True, "attachments": False, "quick_replies": True}
    )
    enabled: bool = True


class SendCustomChannelOutboundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recipient_id: str = Field(..., min_length=1, max_length=256)
    text: str = Field(..., min_length=1, max_length=8000)
    session_id: Optional[str] = Field(default=None, max_length=256)
    metadata: dict[str, Any] = Field(default_factory=dict)


class InstallPluginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manifest: dict[str, Any]
    config: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class UpdatePluginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: Optional[bool] = None
    config: Optional[dict[str, Any]] = None


class ExternalKBQueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    endpoint_url: str = Field(..., max_length=1024)
    api_key: Optional[str] = Field(default=None, max_length=4096)
    auth_header: str = Field(default="Authorization", min_length=1, max_length=128)
    query: str = Field(..., min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=20)


# ---------------------------------------------------------------------------
# 1. External MCP Servers CRUD + Tool Discovery / Execution
# ---------------------------------------------------------------------------


def _sanitize_mcp_server(row: dict[str, Any]) -> dict[str, Any]:
    clean = dict(row)
    enc = clean.pop("auth_secret_encrypted", None)
    clean["has_auth_secret"] = bool(enc)
    return clean


@router.get("/api/v1/bots/{bot_id}/mcp-servers")
async def list_external_mcp_servers(
    bot_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    await verify_bot_permission(bot_id, user, "mcp")
    res = await run_db(
        lambda: supabase.table("chatty_external_mcp_servers")
        .select("*")
        .eq("bot_id", bot_id)
        .order("created_at", desc=False)
        .execute()
    )
    return {"ok": True, "servers": [_sanitize_mcp_server(r) for r in (res.data or [])]}


@router.post("/api/v1/bots/{bot_id}/mcp-servers", status_code=201)
async def create_external_mcp_server(
    bot_id: str,
    body: CreateExternalMCPServerRequest,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    role = await verify_bot_permission(bot_id, user, "mcp")
    _reject_viewer_write(role, "register external MCP servers")
    safe_url = await _validate_https_ssrf(body.url, "url")

    secret_enc = (
        encrypt_secret(body.auth_secret.strip())
        if (body.auth_type != "none" and body.auth_secret and body.auth_secret.strip())
        else None
    )
    row = {
        "bot_id": bot_id,
        "name": body.name.strip(),
        "url": safe_url,
        "auth_type": body.auth_type,
        "auth_header": body.auth_header.strip(),
        "auth_secret_encrypted": secret_enc,
        "allowed_tools": [t.strip() for t in body.allowed_tools if t and t.strip()],
        "timeout_ms": body.timeout_ms,
        "enabled": body.enabled,
    }
    res = await run_db(
        lambda: supabase.table("chatty_external_mcp_servers").insert(row).execute()
    )
    saved = (res.data or [row])[0]
    return {"ok": True, "server": _sanitize_mcp_server(saved)}


@router.delete("/api/v1/bots/{bot_id}/mcp-servers/{server_id}")
async def delete_external_mcp_server(
    bot_id: str,
    server_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    role = await verify_bot_permission(bot_id, user, "mcp")
    _reject_viewer_write(role, "delete external MCP servers")
    await run_db(
        lambda: supabase.table("chatty_external_mcp_servers")
        .delete()
        .eq("bot_id", bot_id)
        .eq("id", server_id)
        .execute()
    )
    return {"ok": True, "deleted": True}


@router.get("/api/v1/bots/{bot_id}/mcp-servers/{server_id}/tools")
async def discover_external_mcp_server_tools(
    bot_id: str,
    server_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    await verify_bot_permission(bot_id, user, "mcp")
    res = await run_db(
        lambda: supabase.table("chatty_external_mcp_servers")
        .select("*")
        .eq("bot_id", bot_id)
        .eq("id", server_id)
        .limit(1)
        .execute()
    )
    if not res or not res.data:
        raise HTTPException(status_code=404, detail="External MCP server not found")
    server = ExternalMCPServerConfig.from_row(res.data[0])
    try:
        tools = await list_tools(server)
    except ssrf.UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ExternalMCPError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "server_id": server_id, "tools": tools}


@router.post("/api/v1/bots/{bot_id}/mcp-servers/{server_id}/tools/{tool_name}/invoke")
async def invoke_external_mcp_server_tool(
    bot_id: str,
    server_id: str,
    tool_name: str,
    body: InvokeExternalMCPToolRequest,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    role = await verify_bot_permission(bot_id, user, "mcp")
    _reject_viewer_write(role, "invoke external MCP tools")
    res = await run_db(
        lambda: supabase.table("chatty_external_mcp_servers")
        .select("*")
        .eq("bot_id", bot_id)
        .eq("id", server_id)
        .limit(1)
        .execute()
    )
    if not res or not res.data:
        raise HTTPException(status_code=404, detail="External MCP server not found")
    server = ExternalMCPServerConfig.from_row(res.data[0])
    try:
        result = await call_tool(server, tool_name, body.arguments)
    except ExternalMCPToolNotAllowedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ssrf.UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ExternalMCPError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "tool": tool_name, "result": result}


# ---------------------------------------------------------------------------
# 2. Pluggable Channel Registry & Generic Bidirectional Channel API
# ---------------------------------------------------------------------------


def _sanitize_custom_channel(row: dict[str, Any]) -> dict[str, Any]:
    clean = dict(row)
    clean.pop("signing_secret_encrypted", None)
    return clean


@router.get("/api/v1/channels/adapters")
async def list_registered_channel_adapters(
    bot_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """List dynamically registered channel adapters scoped strictly to the authorized `bot_id`."""
    await verify_bot_permission(bot_id, user, "integrations")
    return {"ok": True, "bot_id": bot_id, "adapters": list_adapters(bot_id=bot_id)}


@router.get("/api/v1/bots/{bot_id}/channels/custom")
async def list_custom_channels(
    bot_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    await verify_bot_permission(bot_id, user, "integrations")
    res = await run_db(
        lambda: supabase.table("chatty_custom_channels")
        .select("*")
        .eq("bot_id", bot_id)
        .order("created_at", desc=False)
        .execute()
    )
    return {"ok": True, "channels": [_sanitize_custom_channel(r) for r in (res.data or [])]}


@router.post("/api/v1/bots/{bot_id}/channels/custom", status_code=201)
async def create_custom_channel(
    bot_id: str,
    body: CreateCustomChannelRequest,
    response: Response,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    role = await verify_bot_permission(bot_id, user, "integrations")
    _reject_viewer_write(role, "register custom channels")
    safe_url = await _validate_https_ssrf(body.outbound_webhook_url, "outbound_webhook_url")

    clean_slug = body.slug.strip().lower()
    raw_secret = _generate_webhook_signing_secret()
    secret_enc = encrypt_secret(raw_secret)

    row = {
        "bot_id": bot_id,
        "slug": clean_slug,
        "name": body.name.strip(),
        "outbound_webhook_url": safe_url,
        "signing_secret_encrypted": secret_enc,
        "capabilities": body.capabilities,
        "enabled": body.enabled,
    }
    res = await run_db(
        lambda: supabase.table("chatty_custom_channels").insert(row).execute()
    )
    saved = (res.data or [row])[0]

    try:
        adapter = GenericWebhookChannelAdapter.from_row(saved)
        register_adapter(f"{bot_id}:{clean_slug}", adapter)
    except Exception:
        logger.debug("Failed to cache custom channel adapter in local registry", exc_info=True)

    response.headers["Cache-Control"] = "no-store"
    return {
        "ok": True,
        "channel": _sanitize_custom_channel(saved),
        "signing_secret": raw_secret,
    }


@router.delete("/api/v1/bots/{bot_id}/channels/custom/{channel_id}")
async def delete_custom_channel(
    bot_id: str,
    channel_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    role = await verify_bot_permission(bot_id, user, "integrations")
    _reject_viewer_write(role, "delete custom channels")
    existing = await run_db(
        lambda: supabase.table("chatty_custom_channels")
        .select("id, slug")
        .eq("bot_id", bot_id)
        .eq("id", channel_id)
        .limit(1)
        .execute()
    )
    slug = existing.data[0].get("slug") if (existing and existing.data) else None
    del_res = await run_db(
        lambda: supabase.table("chatty_custom_channels")
        .delete()
        .eq("bot_id", bot_id)
        .eq("id", channel_id)
        .execute()
    )
    if not slug and del_res and del_res.data:
        slug = del_res.data[0].get("slug")
    if slug:
        unregister_adapter(f"{bot_id}:{str(slug).strip().lower()}")
    return {"ok": True, "deleted": True}


@router.post("/api/v1/channels/{channel_id}/inbound")
async def generic_channel_inbound(
    channel_id: str,
    request: Request,
) -> dict[str, Any]:
    """Receive an authenticated inbound message on a custom webhook channel.

    Enforces Standard Webhooks HMAC-SHA256 verification with strict <= 300s
    timestamp replay protection before accepting or normalizing the message.
    """
    raw_body = await request.body()
    res = await run_db(
        lambda: supabase.table("chatty_custom_channels")
        .select("*")
        .eq("id", channel_id)
        .eq("enabled", True)
        .limit(1)
        .execute()
    )
    if not res or not res.data:
        raise HTTPException(status_code=404, detail="Custom channel not found or disabled")

    channel_row = res.data[0]
    adapter = GenericWebhookChannelAdapter.from_row(channel_row)
    valid, reason = adapter.verify_inbound(request.headers, raw_body)
    if not valid:
        raise HTTPException(
            status_code=401,
            detail=f"Invalid channel webhook signature ({reason})",
        )

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Payload must be a JSON object")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc

    try:
        normalized = adapter.normalize_inbound(payload, bot_id=channel_row["bot_id"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Run lifecycle hook bus (`before_incoming_message`)
    try:
        hook_res = await dispatch_hook(
            channel_row["bot_id"],
            "before_incoming_message",
            {
                "channel": normalized["channel"],
                "session_id": normalized["session_id"],
                "sender_id": normalized["sender_id"],
                "text": normalized["text"],
                "metadata": normalized["metadata"],
            },
        )
        if hook_res.blocked:
            return {
                "ok": True,
                "accepted": False,
                "blocked": True,
                "block_reason": hook_res.block_reason,
                "message": normalized,
            }
        if "text" in hook_res.payload:
            normalized["text"] = hook_res.payload["text"]
    except HookExecutionError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return {
        "ok": True,
        "accepted": True,
        "message": normalized,
    }


@router.post("/api/v1/bots/{bot_id}/channels/{channel_id}/outbound")
async def generic_channel_outbound(
    bot_id: str,
    channel_id: str,
    body: SendCustomChannelOutboundRequest,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Send a Standard-Webhooks-signed outbound message through a custom channel."""
    role = await verify_bot_permission(bot_id, user, "inbox")
    _reject_viewer_write(role, "send custom channel outbound messages")
    res = await run_db(
        lambda: supabase.table("chatty_custom_channels")
        .select("*")
        .eq("bot_id", bot_id)
        .eq("id", channel_id)
        .eq("enabled", True)
        .limit(1)
        .execute()
    )
    if not res or not res.data:
        raise HTTPException(status_code=404, detail="Custom channel not found or disabled")
    adapter = GenericWebhookChannelAdapter.from_row(res.data[0])
    try:
        delivery = await adapter.send_outbound(
            body.recipient_id,
            body.text,
            session_id=body.session_id,
            metadata=body.metadata,
        )
    except ssrf.UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "delivery": delivery}


# ---------------------------------------------------------------------------
# 3. Versioned Plugin Manifest Validation, Installation CRUD & External KB API
# ---------------------------------------------------------------------------


def _sanitize_plugin(row: dict[str, Any]) -> dict[str, Any]:
    clean = dict(row)
    cfg_enc = clean.pop("config_encrypted", None)
    sec_enc = clean.pop("signing_secret_encrypted", None)
    clean["has_config"] = bool(cfg_enc)
    clean["has_signing_secret"] = bool(sec_enc)
    return clean


@router.post("/api/v1/plugins/validate-manifest")
async def validate_manifest_endpoint(
    raw_manifest: dict[str, Any],
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Validate a `chatty-plugin.json` manifest against the strict v1.0 schema."""
    try:
        manifest: PluginManifest = validate_plugin_manifest(raw_manifest)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc
    return {"ok": True, "valid": True, "manifest": manifest.model_dump()}


@router.get("/api/v1/bots/{bot_id}/plugins")
async def list_installed_plugins(
    bot_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    await verify_bot_permission(bot_id, user, "developer")
    res = await run_db(
        lambda: supabase.table("chatty_installed_plugins")
        .select("*")
        .eq("bot_id", bot_id)
        .order("created_at", desc=False)
        .execute()
    )
    return {"ok": True, "plugins": [_sanitize_plugin(r) for r in (res.data or [])]}


@router.post("/api/v1/bots/{bot_id}/plugins", status_code=201)
async def install_plugin(
    bot_id: str,
    body: InstallPluginRequest,
    response: Response,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    role = await verify_bot_permission(bot_id, user, "developer")
    _reject_viewer_write(role, "install plugins")
    try:
        manifest = validate_plugin_manifest(body.manifest)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()) from exc

    try:
        await assert_manifest_urls_safe(manifest)
    except ssrf.UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=f"Unsafe plugin URL: {exc}") from exc

    raw_signing_secret = _generate_webhook_signing_secret()
    config_enc = encrypt_secret(json.dumps(body.config)) if body.config else None

    row = {
        "bot_id": bot_id,
        "plugin_id": manifest.id,
        "version": manifest.version,
        "manifest": manifest.model_dump(),
        "config_encrypted": config_enc,
        "signing_secret_encrypted": encrypt_secret(raw_signing_secret),
        "enabled": body.enabled,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    res = await run_db(
        lambda: supabase.table("chatty_installed_plugins")
        .upsert(row, on_conflict="bot_id,plugin_id")
        .execute()
    )
    saved = (res.data or [row])[0]
    response.headers["Cache-Control"] = "no-store"
    return {
        "ok": True,
        "plugin": _sanitize_plugin(saved),
        "signing_secret": raw_signing_secret,
    }


@router.patch("/api/v1/bots/{bot_id}/plugins/{plugin_id}")
async def update_installed_plugin(
    bot_id: str,
    plugin_id: str,
    body: UpdatePluginRequest,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    role = await verify_bot_permission(bot_id, user, "developer")
    _reject_viewer_write(role, "update installed plugins")
    patch: dict[str, Any] = {"updated_at": datetime.now(timezone.utc).isoformat()}
    if body.enabled is not None:
        patch["enabled"] = body.enabled
    if body.config is not None:
        patch["config_encrypted"] = encrypt_secret(json.dumps(body.config))
    res = await run_db(
        lambda: supabase.table("chatty_installed_plugins")
        .update(patch)
        .eq("bot_id", bot_id)
        .eq("plugin_id", plugin_id)
        .execute()
    )
    if not res or not res.data:
        raise HTTPException(status_code=404, detail="Installed plugin not found")
    return {"ok": True, "plugin": _sanitize_plugin(res.data[0])}


@router.delete("/api/v1/bots/{bot_id}/plugins/{plugin_id}")
async def uninstall_plugin(
    bot_id: str,
    plugin_id: str,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    role = await verify_bot_permission(bot_id, user, "developer")
    _reject_viewer_write(role, "uninstall plugins")
    await run_db(
        lambda: supabase.table("chatty_installed_plugins")
        .delete()
        .eq("bot_id", bot_id)
        .eq("plugin_id", plugin_id)
        .execute()
    )
    return {"ok": True, "deleted": True}


@router.post("/api/v1/bots/{bot_id}/external-kb/query")
async def query_external_kb_route(
    bot_id: str,
    body: ExternalKBQueryRequest,
    user: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Query an external Knowledge Base / RAG API endpoint and return normalized citations."""
    await verify_bot_permission(bot_id, user, "knowledge")
    try:
        citations = await query_external_kb(
            body.endpoint_url,
            body.api_key,
            body.query,
            top_k=body.top_k,
            auth_header=body.auth_header,
        )
    except ssrf.UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "citations": citations}
