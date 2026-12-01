---
name: chatty
description: Use the Chatty Streamable HTTP MCP server (81 tools, 9 resources, 5 prompts) to manage Chatty chatbots, RAG knowledge bases, visual flows, proactive campaigns, live inbox conversations, leads, calendar bookings, voice agents, WooCommerce, analytics scorecards, guardrails, team access, billing, and compliance from Claude Code, Codex, Cursor, or any MCP client.
---

# Chatty Integration

Use the bundled `chatty` MCP server for Chatty account operations. The server connects over **Streamable HTTP** (`https://api.chatty.personaliai.com/mcp`, or your self-hosted `/mcp` endpoint) with OAuth 2.0 PKCE and exposes **81 tools, 9 resources, and 5 prompts** backed by the live Chatty account.

## When to use

- Creating, inspecting, updating, cloning, or auditing Chatty chatbots and widget designs.
- Managing RAG knowledge sources, website crawls, document uploads, cloud storage syncs, or Help Center categories and articles.
- Reading or updating visual conversation flows, proactive campaigns, lead capture, calendar integrations, WooCommerce syncs, Slack escalations, WhatsApp channels, or LiveKit voice agents.
- Reviewing inbox conversations, adding internal notes, handing over to human agents, or exporting leads/visitor GDPR records.
- Auditing performance using the 5-pillar scorecard (`get_bot_performance_scorecard`), sentiment trends, CSAT, and knowledge gap discovery.

## Operating rules

1. **Inspect before mutating**: Prefer read-only tools (`list_chatbots`, `get_chatbot`, `list_knowledge_sources`, `get_conversation_flow`, `list_campaigns`, `list_webhook_subscriptions`, `list_api_keys`, `get_bot_performance_scorecard`) before making changes whenever the exact target resource or current configuration is not yet verified.
2. **Never invent identifiers**: Treat MCP responses as the source of truth for `bot_id`, `source_id`, `campaign_id`, `subscription_id`, `key_id`, permissions, and billing state.
3. **Never expose secrets**: Never print or hardcode `SUPABASE_SECRET_KEY`, `FUNCTION_SECRET`, `BYOK_ENCRYPTION_KEY`, customer identity signing secrets, or raw API keys in client-side code or logs. Use `get_customer_identity_guide` for safe server-minted HS256 JWT identity flows.
4. **Scope strictly to user intent**: Operate only on the Chatty resources named by the user or unambiguously implied by the current session.

## Mandatory user-confirmation guardrails (destructive & high-impact tools)

**ALWAYS pause and request explicit user confirmation** — stating the exact resource name, ID, and irreversible impact — before calling any of these destructive or security-sensitive tools:

- **`delete_chatbot`**: Permanently deletes the chatbot and its associated configuration/data.
- **`purge_bot_knowledge`**: Bulk-deletes indexed knowledge sources and vector embeddings (either all sources or all sources matching `source_type`).
- **`delete_campaign`**: Permanently removes a proactive visitor campaign.
- **`delete_webhook_subscription`**: Permanently deletes a webhook endpoint, stopping downstream event delivery.
- **`revoke_api_key`**: Immediately invalidates a Developer API key, which will break any production integration using it.
- **`configure_byok`**: Replaces or updates the bot's Bring-Your-Own-Key LLM provider credentials (also never ask the user to paste keys into insecure tracked files).

Also confirm before calling `delete_knowledge_source`, `delete_help_center_category`, `delete_help_center_article`, `human_agent_takeover` / `send_agent_message` (which contact live visitors), or `manage_team_members` with `action="remove"`.

## Verified MCP tool reference (`backend/app/routers/mcp.py`)

- **Bot Lifecycle & Instructions (8)**: `list_chatbots`, `create_chatbot`, `get_chatbot`, `update_chatbot`, `clone_chatbot`, `delete_chatbot`, `update_chatbot_instructions`, `get_chatbot_instructions`
- **Design Studio & Embeds (4)**: `customize_widget_styling`, `analyze_widget_design`, `preview_widget_html`, `generate_embed_code`
- **Visual Flows (2)**: `get_conversation_flow`, `update_conversation_flow`
- **Proactive Campaigns (5)**: `create_campaign`, `list_campaigns`, `update_campaign`, `delete_campaign`, `get_campaign_analytics`
- **Knowledge & RAG (10)**: `add_chatbot_knowledge`, `crawl_website_knowledge`, `upload_knowledge_document`, `sync_cloud_storage`, `list_knowledge_sources`, `delete_knowledge_source`, `test_rag_retrieval`, `get_knowledge_sync_status`, `purge_bot_knowledge`, `test_chatbot_reply`
- **Help Center (10)**: `list_help_center_categories`, `create_help_center_category`, `update_help_center_category`, `delete_help_center_category`, `list_help_center_articles`, `get_help_center_article`, `create_help_center_article`, `update_help_center_article`, `delete_help_center_article`, `get_help_center_analytics`
- **Inbox & Customer Identity (7)**: `list_conversations`, `get_conversation_transcript`, `human_agent_takeover`, `send_agent_message`, `add_conversation_internal_note`, `list_conversation_notes`, `get_customer_identity_guide`
- **Leads, Calendar & GDPR (7)**: `configure_lead_capture`, `list_leads`, `export_leads`, `get_mailbox_logs`, `export_visitor_data`, `configure_calendar_integration`, `list_meetings`
- **Analytics & Scorecard (5)**: `analyze_chatbot`, `discover_knowledge_gaps`, `analyze_sentiment_trends`, `get_feedback_and_csat`, `get_bot_performance_scorecard`
- **Security, Guardrails, Team, Webhooks, API Keys & Billing (13)**: `configure_guardrails`, `configure_byok`, `manage_team_members`, `configure_notifications`, `create_webhook_subscription`, `list_webhook_subscriptions`, `delete_webhook_subscription`, `configure_domain_allowlist`, `get_audit_logs`, `get_account_billing`, `list_api_keys`, `create_api_key`, `revoke_api_key`
- **WooCommerce & Channels (5)**: `get_woocommerce_store_status`, `configure_woocommerce`, `sync_woocommerce_products`, `configure_slack_escalation`, `configure_whatsapp_integration`
- **Voice Agent & Demos (5)**: `get_voice_agent_config`, `configure_voice_agent`, `get_voice_agent_embed_code`, `generate_claimable_demo_bot`, `get_dashboard_screenshots`

## Verified MCP resources (9)

- `chatty://bots/list`
- `chatty://bots/{bot_id}/config`
- `chatty://bots/{bot_id}/analytics`
- `chatty://bots/{bot_id}/knowledge-gaps`
- `chatty://bots/{bot_id}/help-center/articles`
- `chatty://bots/{bot_id}/scorecard`
- `chatty://bots/{bot_id}/voice-config`
- `chatty://dashboard/screenshots`
- `chatty://dashboard/screenshots/{tab_id}`

## Verified MCP prompts (5)

- `audit-and-optimize-bot`
- `build-bot-from-brand`
- `setup-voice-agent`
- `outreach-prepare-demo-bot`
- `onboard-account-or-bot`
