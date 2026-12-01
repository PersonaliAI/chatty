"""Export authoritative OpenAPI 3.1 and AsyncAPI 3.0 (SSE & Standard Webhooks) contracts.

Usage:
    python scripts/export_specs.py

Writes:
    backend/specs/openapi.json
    backend/specs/asyncapi-sse.yaml
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any

import yaml

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

SPECS_DIR = BACKEND_DIR / "specs"
OPENAPI_OUT = SPECS_DIR / "openapi.json"
ASYNCAPI_OUT = SPECS_DIR / "asyncapi-sse.yaml"


def _bootstrap_offline_env() -> None:
    """Provide safe placeholder env vars when exporting specs offline without live secrets."""
    os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
    os.environ.setdefault("SUPABASE_SECRET_KEY", "sb_secret_spec_export_placeholder")
    os.environ.setdefault("SUPABASE_ANON_KEY", "spec-export-anon-key")
    os.environ.setdefault("SUPABASE_JWT_SECRET", "spec-export-jwt-secret")
    os.environ.setdefault("FUNCTION_SECRET", "spec-export-function-secret-32-bytes")
    os.environ.setdefault("BYOK_ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    if "main" not in sys.modules:
        try:
            from google import genai as _genai
            _genai.Client = lambda *a, **k: object()
        except Exception:
            pass


def build_asyncapi_spec() -> dict[str, Any]:
    """Build the authoritative AsyncAPI 3.0 contract for SSE streams, widget identity, and Standard Webhooks."""
    from plugins import notifications as notify
    from app.services.plugin_platform.manifest import LIFECYCLE_HOOK_EVENTS

    webhook_events = list(notify.WEBHOOK_EVENTS)

    return {
        "asyncapi": "3.0.0",
        "info": {
            "title": "Chatty Realtime SSE, Widget Identity & Standard Webhooks Contract",
            "version": "1.0.0",
            "description": (
                "Authoritative asynchronous wire contract for Chatty Server-Sent Events (SSE), "
                "visitor contact-identity token exchange, outbound Standard Webhooks deliveries, "
                "custom bidirectional channels, and plugin lifecycle hooks."
            ),
            "license": {
                "name": "MIT",
                "url": "https://opensource.org/licenses/MIT",
            },
        },
        "defaultContentType": "application/json",
        "servers": {
            "production": {
                "host": "api.personaliai.com",
                "protocol": "https",
                "description": "Chatty Cloud Run API Gateway",
            },
            "local": {
                "host": "localhost:8080",
                "protocol": "http",
                "description": "Local FastAPI development server",
            },
        },
        "channels": {
            "widgetChatStream": {
                "address": "/api/widget/chat/stream",
                "description": (
                    "POST Server-Sent Events (text/event-stream) endpoint streaming token-by-token "
                    "AI assistant responses for embedded widget and SDK clients. Each SSE frame is "
                    "formatted as `data: <JSON>\\n\\n`."
                ),
                "messages": {
                    "token": {"$ref": "#/components/messages/WidgetStreamToken"},
                    "done": {"$ref": "#/components/messages/WidgetStreamDone"},
                    "paused": {"$ref": "#/components/messages/WidgetStreamPaused"},
                    "error": {"$ref": "#/components/messages/WidgetStreamError"},
                },
            },
            "widgetLive": {
                "address": "/api/widget/live",
                "description": (
                    "GET Server-Sent Events (text/event-stream) channel pushing human-agent replies, "
                    "AI-pause takeover transitions, and bounded 4-minute reconnect directives for an "
                    "active visitor session (`?bot_id=...&session_id=...&after=...`)."
                ),
                "messages": {
                    "agentMessage": {"$ref": "#/components/messages/WidgetLiveMessage"},
                    "aiPaused": {"$ref": "#/components/messages/WidgetLiveAiPaused"},
                    "reconnect": {"$ref": "#/components/messages/WidgetLiveReconnect"},
                },
            },
            "widgetIdentity": {
                "address": "/api/widget/identity",
                "description": (
                    "POST visitor identity exchange issuing or rotating a session-scoped `ci-*` "
                    "visitor credential (`visitor_token`, `session_id`, `expires_at`) and HttpOnly "
                    "`chatty_visitor` cookie for verified cross-channel conversation continuity."
                ),
                "messages": {
                    "identityExchangeRequest": {"$ref": "#/components/messages/WidgetIdentityRequest"},
                    "identityExchangeResponse": {"$ref": "#/components/messages/WidgetIdentityResponse"},
                },
            },
            "standardWebhooks": {
                "address": "webhooks/{event}",
                "description": (
                    "Outbound customer webhooks signed according to the Standard Webhooks specification "
                    "(`webhook-id`, `webhook-timestamp`, `webhook-signature: v1,<base64>` HMAC-SHA256 "
                    "over `<webhook-id>.<webhook-timestamp>.<raw_body>`) with <= 300s replay tolerance."
                ),
                "parameters": {
                    "event": {
                        "description": "Canonical Chatty webhook event type",
                        "enum": webhook_events,
                    }
                },
                "messages": {
                    "webhookEvent": {"$ref": "#/components/messages/StandardWebhookEnvelope"},
                },
            },
            "customChannelInbound": {
                "address": "/api/v1/channels/{channel_id}/inbound",
                "description": (
                    "Generic bidirectional custom channel inbound endpoint authenticated with "
                    "Standard Webhooks HMAC-SHA256 headers and <= 300s timestamp replay guard."
                ),
                "messages": {
                    "channelInbound": {"$ref": "#/components/messages/CustomChannelInboundMessage"},
                    "channelOutbound": {"$ref": "#/components/messages/CustomChannelOutboundMessage"},
                },
            },
            "pluginLifecycleHooks": {
                "address": "plugins/hooks/{hook_event}",
                "description": (
                    "Out-of-process HTTPS plugin lifecycle hook bus signed with Standard Webhooks "
                    "headers and governed by a 3s timeout and per-hook fail_open/fail_closed policy."
                ),
                "parameters": {
                    "hook_event": {
                        "description": "Lifecycle hook stage",
                        "enum": list(LIFECYCLE_HOOK_EVENTS),
                    }
                },
                "messages": {
                    "hookDispatch": {"$ref": "#/components/messages/PluginLifecycleHookEnvelope"},
                },
            },
        },
        "operations": {
            "receiveWidgetChatStream": {
                "action": "receive",
                "channel": {"$ref": "#/channels/widgetChatStream"},
                "summary": "Consume streaming AI assistant frames from POST /api/widget/chat/stream",
            },
            "receiveWidgetLive": {
                "action": "receive",
                "channel": {"$ref": "#/channels/widgetLive"},
                "summary": "Consume human takeover and live agent messages from GET /api/widget/live",
            },
            "exchangeWidgetIdentity": {
                "action": "send",
                "channel": {"$ref": "#/channels/widgetIdentity"},
                "summary": "Exchange optional signed JWT for a credentialed visitor session",
            },
            "deliverStandardWebhook": {
                "action": "send",
                "channel": {"$ref": "#/channels/standardWebhooks"},
                "summary": "Deliver signed Standard Webhooks event payloads to subscriber endpoints",
            },
            "receiveCustomChannelInbound": {
                "action": "receive",
                "channel": {"$ref": "#/channels/customChannelInbound"},
                "summary": "Ingest signed inbound messages from custom third-party channels",
            },
            "dispatchPluginHook": {
                "action": "send",
                "channel": {"$ref": "#/channels/pluginLifecycleHooks"},
                "summary": "Invoke registered out-of-process plugin lifecycle hooks",
            },
        },
        "components": {
            "messages": {
                "WidgetStreamToken": {
                    "name": "WidgetStreamToken",
                    "title": "Streaming text delta frame",
                    "contentType": "application/json",
                    "payload": {
                        "type": "object",
                        "required": ["type", "text"],
                        "properties": {
                            "type": {"type": "string", "const": "token"},
                            "text": {"type": "string", "description": "Visible incremental reply delta"},
                        },
                    },
                },
                "WidgetStreamDone": {
                    "name": "WidgetStreamDone",
                    "title": "Final completed reply frame",
                    "contentType": "application/json",
                    "payload": {
                        "type": "object",
                        "required": ["type", "reply"],
                        "properties": {
                            "type": {"type": "string", "const": "done"},
                            "reply": {"type": "string", "description": "Final persisted assistant reply"},
                            "sources": {
                                "type": "array",
                                "items": {"$ref": "#/components/schemas/SourceCitation"},
                            },
                            "flow_action": {"type": ["object", "null"]},
                            "degraded": {"type": "boolean"},
                        },
                    },
                },
                "WidgetStreamPaused": {
                    "name": "WidgetStreamPaused",
                    "title": "Human takeover pause frame",
                    "contentType": "application/json",
                    "payload": {
                        "type": "object",
                        "required": ["type"],
                        "properties": {
                            "type": {"type": "string", "const": "paused"},
                            "reply": {"type": "string"},
                        },
                    },
                },
                "WidgetStreamError": {
                    "name": "WidgetStreamError",
                    "title": "Fatal stream error frame",
                    "contentType": "application/json",
                    "payload": {
                        "type": "object",
                        "required": ["type", "detail"],
                        "properties": {
                            "type": {"type": "string", "const": "error"},
                            "detail": {"type": "string"},
                        },
                    },
                },
                "WidgetLiveMessage": {
                    "name": "WidgetLiveMessage",
                    "title": "Live human agent reply",
                    "contentType": "application/json",
                    "payload": {
                        "type": "object",
                        "required": ["type", "content", "created_at", "sender"],
                        "properties": {
                            "type": {"type": "string", "const": "message"},
                            "content": {"type": "string"},
                            "created_at": {"type": "string", "format": "date-time"},
                            "sender": {"type": "string", "enum": ["human"]},
                            "sender_name": {"type": ["string", "null"]},
                            "sender_avatar": {"type": ["string", "null"]},
                        },
                    },
                },
                "WidgetLiveAiPaused": {
                    "name": "WidgetLiveAiPaused",
                    "title": "AI pause / agent takeover transition",
                    "contentType": "application/json",
                    "payload": {
                        "type": "object",
                        "required": ["type", "value"],
                        "properties": {
                            "type": {"type": "string", "const": "ai_paused"},
                            "value": {"type": "boolean"},
                            "assigned_agent_name": {"type": ["string", "null"]},
                            "assigned_agent_avatar": {"type": ["string", "null"]},
                        },
                    },
                },
                "WidgetLiveReconnect": {
                    "name": "WidgetLiveReconnect",
                    "title": "Graceful SSE reconnect directive",
                    "contentType": "application/json",
                    "payload": {
                        "type": "object",
                        "required": ["type"],
                        "properties": {
                            "type": {"type": "string", "const": "reconnect"},
                        },
                    },
                },
                "WidgetIdentityRequest": {
                    "name": "WidgetIdentityRequest",
                    "title": "Visitor identity exchange request",
                    "contentType": "application/json",
                    "payload": {
                        "type": "object",
                        "required": ["bot_id"],
                        "properties": {
                            "bot_id": {"type": "string", "format": "uuid"},
                            "identity_token": {"type": ["string", "null"]},
                            "new_conversation": {"type": "boolean", "default": False},
                        },
                    },
                },
                "WidgetIdentityResponse": {
                    "name": "WidgetIdentityResponse",
                    "title": "Issued visitor session credential",
                    "contentType": "application/json",
                    "payload": {
                        "type": "object",
                        "required": ["visitor_token", "session_id", "expires_at"],
                        "properties": {
                            "visitor_token": {"type": "string"},
                            "session_id": {"type": "string", "pattern": "^ci-"},
                            "expires_at": {"type": "string", "format": "date-time"},
                        },
                    },
                },
                "StandardWebhookEnvelope": {
                    "name": "StandardWebhookEnvelope",
                    "title": "Standard Webhooks event delivery",
                    "contentType": "application/json",
                    "headers": {"$ref": "#/components/schemas/StandardWebhookHeaders"},
                    "payload": {
                        "type": "object",
                        "required": ["event", "bot_id", "timestamp", "data"],
                        "properties": {
                            "event": {"type": "string", "enum": webhook_events},
                            "bot_id": {"type": "string", "format": "uuid"},
                            "session_id": {"type": "string"},
                            "timestamp": {"type": "string", "format": "date-time"},
                            "data": {"type": "object"},
                        },
                    },
                },
                "CustomChannelInboundMessage": {
                    "name": "CustomChannelInboundMessage",
                    "title": "Signed inbound message for custom channel",
                    "contentType": "application/json",
                    "headers": {"$ref": "#/components/schemas/StandardWebhookHeaders"},
                    "payload": {
                        "type": "object",
                        "required": ["sender_id", "text"],
                        "properties": {
                            "sender_id": {"type": "string"},
                            "sender_name": {"type": "string"},
                            "session_id": {"type": "string"},
                            "message_id": {"type": "string"},
                            "text": {"type": "string"},
                            "attachments": {"type": "array", "items": {"type": "object"}},
                            "metadata": {"type": "object"},
                        },
                    },
                },
                "CustomChannelOutboundMessage": {
                    "name": "CustomChannelOutboundMessage",
                    "title": "Signed outbound delivery to custom channel",
                    "contentType": "application/json",
                    "headers": {"$ref": "#/components/schemas/StandardWebhookHeaders"},
                    "payload": {
                        "type": "object",
                        "required": ["event", "channel", "bot_id", "recipient_id", "text", "timestamp"],
                        "properties": {
                            "event": {"type": "string", "const": "channel.message.outbound"},
                            "channel": {"type": "string"},
                            "channel_id": {"type": "string"},
                            "bot_id": {"type": "string"},
                            "recipient_id": {"type": "string"},
                            "session_id": {"type": "string"},
                            "text": {"type": "string"},
                            "metadata": {"type": "object"},
                            "timestamp": {"type": "integer"},
                        },
                    },
                },
                "PluginLifecycleHookEnvelope": {
                    "name": "PluginLifecycleHookEnvelope",
                    "title": "Out-of-process plugin lifecycle hook payload",
                    "contentType": "application/json",
                    "headers": {"$ref": "#/components/schemas/StandardWebhookHeaders"},
                    "payload": {
                        "type": "object",
                        "required": ["event", "bot_id", "plugin_id", "plugin_version", "timestamp", "payload"],
                        "properties": {
                            "event": {"type": "string", "enum": list(LIFECYCLE_HOOK_EVENTS)},
                            "bot_id": {"type": "string"},
                            "plugin_id": {"type": "string"},
                            "plugin_version": {"type": "string"},
                            "timestamp": {"type": "integer"},
                            "payload": {"type": "object"},
                        },
                    },
                },
            },
            "schemas": {
                "StandardWebhookHeaders": {
                    "type": "object",
                    "required": ["webhook-id", "webhook-timestamp", "webhook-signature"],
                    "properties": {
                        "webhook-id": {
                            "type": "string",
                            "description": "Unique delivery identifier (e.g. msg_<hex>)",
                        },
                        "webhook-timestamp": {
                            "type": "string",
                            "description": "Unix epoch timestamp in seconds (replay window <= 300s)",
                        },
                        "webhook-signature": {
                            "type": "string",
                            "description": "Space-delimited `v1,<base64(HMAC-SHA256)>` over `<webhook-id>.<webhook-timestamp>.<raw_body>`",
                        },
                    },
                },
                "SourceCitation": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "title": {"type": "string"},
                        "type": {"type": "string"},
                        "url": {"type": ["string", "null"]},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    },
                },
            },
        },
    }


def export_specs(output_dir: Path = SPECS_DIR) -> tuple[Path, Path]:
    """Generate `openapi.json` from `main.app.openapi()` and `asyncapi-sse.yaml`."""
    _bootstrap_offline_env()
    import main

    output_dir.mkdir(parents=True, exist_ok=True)
    openapi_path = output_dir / "openapi.json"
    asyncapi_path = output_dir / "asyncapi-sse.yaml"

    schema = main.app.openapi()
    openapi_path.write_text(
        json.dumps(schema, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    asyncapi_doc = build_asyncapi_spec()
    asyncapi_path.write_text(
        yaml.safe_dump(asyncapi_doc, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return openapi_path, asyncapi_path


def main() -> None:
    openapi_path, asyncapi_path = export_specs()
    print(f"Exported OpenAPI spec  -> {openapi_path}")
    print(f"Exported AsyncAPI spec -> {asyncapi_path}")


if __name__ == "__main__":
    main()
