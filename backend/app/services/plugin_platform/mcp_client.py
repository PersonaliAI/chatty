"""External Streamable HTTP MCP Client (JSON-RPC 2.0).

Connects Chatty bots to remote third-party MCP servers so bots can discover and
invoke external tools at runtime with defense-in-depth protections:
  * HTTPS-only URLs executed exclusively through `ssrf.request_async(..., follow_redirects=False)`.
  * AES-256-GCM decrypted auth headers (`bearer`, `api_key`, `basic`, `none`).
  * Per-server `allowed_tools` allowlist enforced on both `tools/list` and `tools/call`.
  * Strict timeout budget + `CircuitBreakerRegistry` fault isolation.
  * Converter to OpenAI/Gemini-compatible function tool declarations for `widget_brain.py`.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import json
import logging
import re
import uuid
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from app.core import ssrf
from app.core.circuit_breaker import CircuitBreakerOpenError, CircuitBreakerRegistry
from app.core.clients import supabase
from app.core.crypto import decrypt_secret
from app.core.db import run_db

logger = logging.getLogger("chatty.plugin_platform.mcp_client")

MCP_PROTOCOL_VERSION = "2025-03-26"
_SAFE_IDENT_RE = re.compile(r"[^a-zA-Z0-9_]+")


class ExternalMCPError(RuntimeError):
    """Raised when a remote MCP call fails or returns a JSON-RPC error."""


class ExternalMCPToolNotAllowedError(PermissionError):
    """Raised when an invocation attempts to call a tool outside `allowed_tools`."""


@dataclass
class ExternalMCPServerConfig:
    """Runtime representation of a `chatty_external_mcp_servers` row."""

    id: str
    bot_id: str
    name: str
    url: str
    auth_type: str = "none"
    auth_header: str = "Authorization"
    auth_secret_encrypted: Optional[str] = None
    allowed_tools: list[str] = field(default_factory=list)
    timeout_ms: int = 8000
    enabled: bool = True

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "ExternalMCPServerConfig":
        return cls(
            id=str(row.get("id") or ""),
            bot_id=str(row.get("bot_id") or ""),
            name=str(row.get("name") or "External MCP"),
            url=str(row.get("url") or "").strip(),
            auth_type=str(row.get("auth_type") or "none").strip().lower(),
            auth_header=str(row.get("auth_header") or "Authorization").strip() or "Authorization",
            auth_secret_encrypted=row.get("auth_secret_encrypted"),
            allowed_tools=[str(t).strip() for t in (row.get("allowed_tools") or []) if str(t).strip()],
            timeout_ms=int(row.get("timeout_ms") or 8000),
            enabled=bool(row.get("enabled", True)),
        )

    @property
    def timeout_seconds(self) -> float:
        return min(max(self.timeout_ms / 1000.0, 0.5), 30.0)

    def is_tool_allowed(self, tool_name: str) -> bool:
        """If `allowed_tools` is non-empty, only explicitly listed tools may be listed/invoked."""
        if not self.allowed_tools:
            return True
        return tool_name in self.allowed_tools


def _assert_https_mcp_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ssrf.UnsafeURLError(f"External MCP server URL must use https:// (got {url!r})")
    return cleaned


def build_mcp_auth_headers(server: ExternalMCPServerConfig) -> dict[str, str]:
    """Decrypt the configured server credential and produce outbound auth headers."""
    auth_type = (server.auth_type or "none").lower()
    if auth_type == "none" or not server.auth_secret_encrypted:
        return {}

    secret = decrypt_secret(server.auth_secret_encrypted).strip()
    if not secret:
        return {}

    if auth_type == "bearer":
        return {"Authorization": f"Bearer {secret}"}
    if auth_type == "api_key":
        header_name = server.auth_header or "X-API-Key"
        return {header_name: secret}
    if auth_type == "basic":
        encoded = (
            base64.b64encode(secret.encode("utf-8")).decode("ascii")
            if ":" in secret
            else secret
        )
        return {"Authorization": f"Basic {encoded}"}
    return {}


def _parse_mcp_response(response: httpx.Response, expected_id: str) -> dict[str, Any]:
    """Parse either direct JSON or Streamable HTTP SSE (`text/event-stream`) JSON-RPC payloads."""
    content_type = (response.headers.get("content-type") or "").lower()

    if "text/event-stream" in content_type:
        last_payload: Optional[dict[str, Any]] = None
        for raw_line in response.text.splitlines():
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if not data_str or data_str == "[DONE]":
                continue
            try:
                parsed = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                last_payload = parsed
                if str(parsed.get("id") or "") == expected_id:
                    return parsed
        if last_payload is not None:
            return last_payload
        raise ExternalMCPError("Remote MCP SSE response contained no JSON-RPC payload")

    try:
        body = response.json()
    except Exception as exc:
        raise ExternalMCPError(f"Invalid JSON from remote MCP server: {exc}") from exc

    if not isinstance(body, dict):
        raise ExternalMCPError("Remote MCP server returned non-object JSON-RPC payload")
    return body


async def _jsonrpc_request(
    server: ExternalMCPServerConfig,
    method: str,
    params: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Execute one SSRF-safe, circuit-breaker-protected JSON-RPC 2.0 request."""
    url = _assert_https_mcp_url(server.url)
    req_id = f"chatty_{uuid.uuid4().hex[:12]}"
    rpc_body: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": method,
        "params": params if params is not None else {},
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        **build_mcp_auth_headers(server),
    }

    breaker_key = f"ext_mcp:{server.id or urlparse(url).hostname}"
    breaker = CircuitBreakerRegistry.get_instance().get_or_create(
        breaker_key,
        failure_threshold=4,
        recovery_timeout=30.0,
    )

    async def _do_call() -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=server.timeout_seconds) as client:
            resp = await ssrf.request_async(
                client,
                "POST",
                url,
                json=rpc_body,
                headers=headers,
                follow_redirects=False,
            )
        if resp.status_code >= 400:
            raise ExternalMCPError(
                f"Remote MCP server '{server.name}' returned HTTP {resp.status_code}"
            )
        payload = _parse_mcp_response(resp, expected_id=req_id)
        if "error" in payload and payload["error"] is not None:
            err = payload["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise ExternalMCPError(f"Remote MCP error ({method}): {msg}")
        result = payload.get("result")
        return result if isinstance(result, dict) else {"value": result}

    try:
        return await breaker.call(_do_call)
    except CircuitBreakerOpenError:
        raise
    except ssrf.UnsafeURLError:
        raise
    except ExternalMCPError:
        raise
    except Exception as exc:
        raise ExternalMCPError(f"Remote MCP request '{method}' failed: {exc}") from exc


async def list_tools(server: ExternalMCPServerConfig) -> list[dict[str, Any]]:
    """Call `tools/list` on a remote MCP server and enforce `server.allowed_tools`."""
    if not server.enabled:
        return []
    result = await _jsonrpc_request(server, "tools/list", {})
    raw_tools = result.get("tools") or []
    if not isinstance(raw_tools, list):
        return []

    filtered: list[dict[str, Any]] = []
    for tool in raw_tools:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "").strip()
        if not name:
            continue
        if not server.is_tool_allowed(name):
            continue
        filtered.append({
            "name": name,
            "description": str(tool.get("description") or f"External MCP tool {name}"),
            "inputSchema": tool.get("inputSchema")
            if isinstance(tool.get("inputSchema"), dict)
            else {"type": "object", "properties": {}},
        })
    return filtered


async def call_tool(
    server: ExternalMCPServerConfig,
    tool_name: str,
    arguments: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Call `tools/call` on a remote MCP server with strict allowlist enforcement."""
    clean_name = (tool_name or "").strip()
    if not clean_name:
        raise ValueError("tool_name is required")
    if not server.enabled:
        raise ExternalMCPToolNotAllowedError(f"External MCP server '{server.name}' is disabled")
    if not server.is_tool_allowed(clean_name):
        raise ExternalMCPToolNotAllowedError(
            f"Tool '{clean_name}' is not in allowed_tools for server '{server.name}'"
        )

    result = await _jsonrpc_request(
        server,
        "tools/call",
        {"name": clean_name, "arguments": arguments or {}},
    )
    return result


def _safe_prefix(value: str, max_len: int = 18) -> str:
    cleaned = _SAFE_IDENT_RE.sub("_", (value or "ext").strip().lower()).strip("_")
    return (cleaned or "ext")[:max_len]


def _normalize_parameters_schema(input_schema: Any) -> dict[str, Any]:
    """Normalize an MCP JSON Schema `inputSchema` for OpenAI/Gemini tool declarations."""
    if not isinstance(input_schema, dict):
        return {"type": "object", "properties": {}}
    schema = dict(input_schema)
    schema.setdefault("type", "object")
    if schema.get("type") == "object":
        schema.setdefault("properties", {})
    # Strip JSON Schema meta keys some providers reject
    schema.pop("$schema", None)
    schema.pop("additionalProperties", None)
    return schema


def mcp_tools_to_llm_declarations(
    server: ExternalMCPServerConfig,
    tools: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, tuple[ExternalMCPServerConfig, str]]]:
    """Convert remote MCP tools into OpenAI/Gemini function declarations + dispatch map.

    Function names are namespaced (`mcp_<server_slug>__<tool_name>`) to guarantee
    zero collision with Chatty's built-in scheduling/CRM/payment tools.
    """
    server_slug = _safe_prefix(server.name or server.id)
    declarations: list[dict[str, Any]] = []
    dispatch_map: dict[str, tuple[ExternalMCPServerConfig, str]] = {}

    for tool in tools:
        orig_name = str(tool.get("name") or "").strip()
        if not orig_name or not server.is_tool_allowed(orig_name):
            continue
        safe_tool = _safe_prefix(orig_name, max_len=40)
        fn_name = f"mcp_{server_slug}__{safe_tool}"[:64]
        if fn_name in dispatch_map:
            continue

        declarations.append({
            "type": "function",
            "function": {
                "name": fn_name,
                "description": str(tool.get("description") or f"Invoke {orig_name} on {server.name}")[:512],
                "parameters": _normalize_parameters_schema(tool.get("inputSchema")),
            },
        })
        dispatch_map[fn_name] = (server, orig_name)

    return declarations, dispatch_map


async def load_bot_external_mcp_servers(bot_id: str) -> list[ExternalMCPServerConfig]:
    """Load enabled external MCP servers configured for `bot_id`."""
    if not bot_id:
        return []
    try:
        res = await run_db(
            lambda: supabase.table("chatty_external_mcp_servers")
            .select("*")
            .eq("bot_id", bot_id)
            .eq("enabled", True)
            .execute()
        )
        return [ExternalMCPServerConfig.from_row(row) for row in (res.data or [])]
    except Exception as exc:
        logger.debug("Could not load external MCP servers for bot=%s (%s)", bot_id, exc)
        return []


async def discover_bot_external_mcp_tools(
    bot_id: str,
) -> tuple[list[dict[str, Any]], dict[str, tuple[ExternalMCPServerConfig, str]]]:
    """Discover all allowed external MCP tools for a bot and convert to LLM declarations."""
    servers = await load_bot_external_mcp_servers(bot_id)
    if not servers:
        return [], {}

    all_decls: list[dict[str, Any]] = []
    all_dispatch: dict[str, tuple[ExternalMCPServerConfig, str]] = {}

    for server in servers:
        try:
            tools = await list_tools(server)
            decls, dispatch = mcp_tools_to_llm_declarations(server, tools)
            all_decls.extend(decls)
            all_dispatch.update(dispatch)
        except Exception as exc:
            logger.warning("External MCP discovery skipped for server '%s': %s", server.name, exc)

    return all_decls, all_dispatch
