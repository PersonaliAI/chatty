"""Strict Pydantic v2 Schema for Versioned `chatty-plugin.json` Manifests.

Validates third-party HTTP webhook and remote MCP plugins before installation:
  * Enforces `schema_version == "1.0"`, slug-safe `id`, and strict SemVer `version`.
  * Enforces HTTPS-only endpoints (no plaintext HTTP, no embedded credentials).
  * Enforces a strict scope allowlist.
  * Declares typed tools, lifecycle hooks, custom channels, and external KB adapters.
"""

from __future__ import annotations

import re
from typing import Any, Literal, Optional
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core import ssrf

PLUGIN_SCHEMA_VERSION = "1.0"

_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}[a-z0-9]$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,46}[a-z0-9]$")
_TOOL_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
_SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)

ALLOWED_PLUGIN_SCOPES: frozenset[str] = frozenset({
    "messages:read",
    "messages:write",
    "rag:read",
    "rag:write",
    "tools:invoke",
    "channels:send",
    "channels:receive",
    "handoff:read",
    "handoff:write",
    "leads:read",
    "leads:write",
    "kb:query",
})

LIFECYCLE_HOOK_EVENTS = (
    "before_incoming_message",
    "after_rag_retrieval",
    "before_outgoing_message",
    "on_handoff",
)
LifecycleHookEvent = Literal[
    "before_incoming_message",
    "after_rag_retrieval",
    "before_outgoing_message",
    "on_handoff",
]


def _validate_https_url(value: str, field_name: str = "url") -> str:
    cleaned = (value or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"{field_name} must use https:// (got {parsed.scheme!r})")
    if not parsed.hostname:
        raise ValueError(f"{field_name} must include a valid hostname")
    if parsed.username or parsed.password:
        raise ValueError(f"{field_name} must not embed user credentials")
    return cleaned


class PluginToolSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=64)
    description: str = Field(..., min_length=1, max_length=512)
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    timeout_ms: int = Field(default=8000, ge=500, le=30000)

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not _TOOL_NAME_RE.match(cleaned):
            raise ValueError(
                "Tool name must start with a letter and contain only letters, digits, underscores, or hyphens"
            )
        return cleaned


class PluginHookSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: LifecycleHookEvent
    url: Optional[str] = Field(default=None, max_length=1024)
    path: Optional[str] = Field(default=None, max_length=256)
    timeout_ms: int = Field(default=3000, ge=250, le=10000)
    failure_policy: Literal["fail_open", "fail_closed"] = "fail_open"

    @field_validator("url")
    @classmethod
    def _check_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return _validate_https_url(v, "hook.url")

    @field_validator("path")
    @classmethod
    def _check_path(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned.startswith("/"):
            raise ValueError("hook.path must start with '/'")
        if ".." in cleaned:
            raise ValueError("hook.path must not contain '..'")
        return cleaned


class PluginChannelSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(..., min_length=3, max_length=48)
    name: str = Field(..., min_length=1, max_length=120)
    outbound_url: Optional[str] = Field(default=None, max_length=1024)
    capabilities: dict[str, Any] = Field(default_factory=dict)

    @field_validator("slug")
    @classmethod
    def _check_slug(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if not _SLUG_RE.match(cleaned):
            raise ValueError("Channel slug must be 3-48 lowercase alphanumeric/underscore/hyphen chars")
        return cleaned

    @field_validator("outbound_url")
    @classmethod
    def _check_outbound_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return _validate_https_url(v, "channel.outbound_url")


class PluginExternalKBSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    endpoint_url: str = Field(..., max_length=1024)
    timeout_ms: int = Field(default=4000, ge=500, le=15000)
    max_results: int = Field(default=5, ge=1, le=20)
    auth_header: str = Field(default="Authorization", min_length=1, max_length=128)

    @field_validator("endpoint_url")
    @classmethod
    def _check_endpoint(cls, v: str) -> str:
        return _validate_https_url(v, "external_kb.endpoint_url")


class PluginManifest(BaseModel):
    """Canonical schema for `chatty-plugin.json` (version 1.0)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    id: str = Field(..., min_length=3, max_length=64)
    version: str = Field(..., min_length=5, max_length=64)
    name: str = Field(..., min_length=1, max_length=120)
    description: str = Field(default="", max_length=1000)
    runtime: Literal["http_webhook", "remote_mcp"]
    endpoint_url: str = Field(..., max_length=1024)
    scopes: list[str] = Field(default_factory=list)
    credentials_schema: dict[str, Any] = Field(default_factory=dict)
    tools: list[PluginToolSpec] = Field(default_factory=list)
    hooks: list[PluginHookSpec] = Field(default_factory=list)
    channels: list[PluginChannelSpec] = Field(default_factory=list)
    external_kb: Optional[PluginExternalKBSpec] = None

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if not _PLUGIN_ID_RE.match(cleaned):
            raise ValueError(
                "Plugin id must be a 3-64 char lowercase slug (alphanumeric, '.', '_', '-')"
            )
        return cleaned

    @field_validator("version")
    @classmethod
    def _check_version(cls, v: str) -> str:
        cleaned = v.strip()
        if not _SEMVER_RE.match(cleaned):
            raise ValueError(f"Plugin version must be valid SemVer (got {v!r})")
        return cleaned

    @field_validator("endpoint_url")
    @classmethod
    def _check_endpoint_url(cls, v: str) -> str:
        return _validate_https_url(v, "endpoint_url")

    @field_validator("scopes")
    @classmethod
    def _check_scopes(cls, v: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw_scope in v:
            scope = str(raw_scope or "").strip()
            if scope not in ALLOWED_PLUGIN_SCOPES:
                raise ValueError(
                    f"Unsupported plugin scope {scope!r}. Allowed: {sorted(ALLOWED_PLUGIN_SCOPES)}"
                )
            if scope not in seen:
                seen.add(scope)
                normalized.append(scope)
        return normalized

    @model_validator(mode="after")
    def _check_unique_declarations(self) -> "PluginManifest":
        tool_names = [t.name for t in self.tools]
        if len(tool_names) != len(set(tool_names)):
            raise ValueError("Plugin manifest contains duplicate tool names")
        chan_slugs = [c.slug for c in self.channels]
        if len(chan_slugs) != len(set(chan_slugs)):
            raise ValueError("Plugin manifest contains duplicate channel slugs")
        return self

    def all_endpoint_urls(self) -> list[str]:
        """Collect every declared outbound HTTPS URL for SSRF pre-validation."""
        urls = [self.endpoint_url]
        for h in self.hooks:
            if h.url:
                urls.append(h.url)
        for c in self.channels:
            if c.outbound_url:
                urls.append(c.outbound_url)
        if self.external_kb:
            urls.append(self.external_kb.endpoint_url)
        return urls

    def resolve_hook_url(self, hook: PluginHookSpec) -> str:
        """Resolve a hook spec to a full HTTPS URL."""
        if hook.url:
            return hook.url
        if hook.path:
            return f"{self.endpoint_url.rstrip('/')}{hook.path}"
        return self.endpoint_url


def validate_plugin_manifest(raw: dict[str, Any]) -> PluginManifest:
    """Validate and return a typed `PluginManifest` instance."""
    return PluginManifest.model_validate(raw)


async def assert_manifest_urls_safe(manifest: PluginManifest) -> None:
    """Verify every outbound endpoint declared in a manifest passes SSRF checks."""
    for url in manifest.all_endpoint_urls():
        await ssrf.assert_safe_url_async(url)
