# Chatty Industry Bot Starter Templates

Production-ready JSON starter kits for launching domain-tuned Chatty AI assistants with safety guardrails, WCAG AA-compliant color palettes, starter RAG knowledge base articles, proactive campaigns, and evaluation test prompts.

## Available starter templates

| File | Industry | Highlights |
|---|---|---|
| [`ecommerce-store.json`](ecommerce-store.json) | E-Commerce & Retail | Sizing guidance, shipping timelines, 30-day returns/exchanges, order-lookup triage, cart recovery campaigns |
| [`healthcare-clinic.json`](healthcare-clinic.json) | Healthcare & Dental | Mandatory emergency red-flag protocol, no-diagnosis guardrails, minimal-PHI safety, insurance/visit prep, booking |
| [`real-estate-agency.json`](real-estate-agency.json) | Real Estate & Brokerage | Buyer budget/timeline/pre-approval qualification, Fair Housing Act compliance, CMA consultations, private tours |
| [`restaurant-hospitality.json`](restaurant-hospitality.json) | Dining & Hospitality | Table reservations, strict allergen cross-contact disclosures, private dining rooms, corkage & group policies |
| [`saas-customer-support.json`](saas-customer-support.json) | B2B SaaS & Developer Tools | Raw-body HMAC-SHA256 webhook debugging, HTTP 401/403/429 diagnostics, credential-leak hygiene, SLA escalation |

## Template JSON schema (`schema_version: "1.0"`)

Each template maps directly to Chatty's MCP tools (`backend/app/routers/mcp.py`) and Admin REST API:

| Top-level key | Target MCP tool(s) | Purpose |
|---|---|---|
| `bot` | `create_chatbot`, `update_chatbot`, `update_chatbot_instructions` | Bot identity, welcome message, system prompt, model, strict mode |
| `widget` | `customize_widget_styling` | WCAG AA `primary_color`, `widget_style`, teaser bubble, conversation starters |
| `lead_capture` | `configure_lead_capture` | In-chat lead capture fields (`enabled`, `collect_name`, `collect_email`, `collect_phone`) |
| `guardrails` | `configure_guardrails` | `strict_mode`, `blocked_topics`, `blocked_keywords`, `fallback_message` |
| `knowledge_base` | `add_chatbot_knowledge` | Starter RAG articles seeded as text knowledge sources |
| `proactive_campaigns` | `create_campaign` | Optional URL-targeted proactive visitor prompts |
| `evaluation_prompts` | `test_chatbot_reply`, `test_rag_retrieval` | Pre-launch regression and guardrail verification prompts |

## How to import a template

### Option 1: Via MCP (Claude Code, Codex, Cursor, Claude Desktop)

With the Chatty Streamable HTTP MCP server connected (`https://api.chatty.personaliai.com/mcp`), prompt your AI coding assistant:

> *"Read `templates/saas-customer-support.json` and provision a new Chatty bot using `create_chatbot`, `customize_widget_styling`, `configure_lead_capture`, `configure_guardrails`, `add_chatbot_knowledge`, and `create_campaign`, then run the `evaluation_prompts` against `test_chatbot_reply`."*

### Option 2: Via Chatty Admin REST API / Dashboard

1. Create a bot in your Chatty dashboard (or via `POST /api/v1/bots` with a `chatty_oat_*` OAuth token) using the fields under `bot`.
2. Customize widget styling and lead capture using the values under `widget` and `lead_capture`.
3. Configure strict grounding and blocked topics under **Guardrails** using `guardrails`.
4. Add each article under `knowledge_base` as a text knowledge source (customize placeholders like hours, fees, and policies for your business before publishing).
5. Verify behavior with the `evaluation_prompts` and run `get_bot_performance_scorecard` once live traffic begins.
