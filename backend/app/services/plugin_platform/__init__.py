"""Enterprise Plugin & Extensibility Platform for Chatty.

Exports:
  * Versioned `chatty-plugin.json` manifest validation (`PluginManifest`, `validate_plugin_manifest`).
  * External Streamable HTTP MCP client (`ExternalMCPServerConfig`, `list_tools`, `call_tool`,
    `mcp_tools_to_llm_declarations`, `discover_bot_external_mcp_tools`).
  * Pluggable `ChannelAdapter` Protocol + Dynamic Registry + `GenericWebhookChannelAdapter`.
  * Out-of-process Lifecycle Hook Bus (`dispatch_hook`) & External KB API (`query_external_kb`).
"""

from app.services.plugin_platform.channel_registry import (
    ChannelAdapter,
    ChannelRegistry,
    GenericWebhookChannelAdapter,
    STANDARD_WEBHOOK_REPLAY_WINDOW_SECONDS,
    get_adapter,
    list_adapters,
    register_adapter,
    sign_standard_webhook_headers,
    unregister_adapter,
    verify_standard_webhook_signature,
)
from app.services.plugin_platform.hook_runner import (
    DEFAULT_HOOK_TIMEOUT_SECONDS,
    HookExecutionError,
    HookResult,
    dispatch_hook,
    query_bot_external_kbs,
    query_external_kb,
)
from app.services.plugin_platform.manifest import (
    ALLOWED_PLUGIN_SCOPES,
    LIFECYCLE_HOOK_EVENTS,
    PLUGIN_SCHEMA_VERSION,
    PluginChannelSpec,
    PluginExternalKBSpec,
    PluginHookSpec,
    PluginManifest,
    PluginToolSpec,
    assert_manifest_urls_safe,
    validate_plugin_manifest,
)
from app.services.plugin_platform.mcp_client import (
    ExternalMCPError,
    ExternalMCPServerConfig,
    ExternalMCPToolNotAllowedError,
    build_mcp_auth_headers,
    call_tool,
    discover_bot_external_mcp_tools,
    list_tools,
    load_bot_external_mcp_servers,
    mcp_tools_to_llm_declarations,
)

__all__ = [
    "ALLOWED_PLUGIN_SCOPES",
    "ChannelAdapter",
    "ChannelRegistry",
    "DEFAULT_HOOK_TIMEOUT_SECONDS",
    "ExternalMCPError",
    "ExternalMCPServerConfig",
    "ExternalMCPToolNotAllowedError",
    "GenericWebhookChannelAdapter",
    "HookExecutionError",
    "HookResult",
    "LIFECYCLE_HOOK_EVENTS",
    "PLUGIN_SCHEMA_VERSION",
    "PluginChannelSpec",
    "PluginExternalKBSpec",
    "PluginHookSpec",
    "PluginManifest",
    "PluginToolSpec",
    "STANDARD_WEBHOOK_REPLAY_WINDOW_SECONDS",
    "assert_manifest_urls_safe",
    "build_mcp_auth_headers",
    "call_tool",
    "discover_bot_external_mcp_tools",
    "dispatch_hook",
    "get_adapter",
    "list_adapters",
    "list_tools",
    "load_bot_external_mcp_servers",
    "mcp_tools_to_llm_declarations",
    "query_bot_external_kbs",
    "query_external_kb",
    "register_adapter",
    "sign_standard_webhook_headers",
    "unregister_adapter",
    "validate_plugin_manifest",
    "verify_standard_webhook_signature",
]
