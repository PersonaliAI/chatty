# Chatty Claims Register & Source of Truth

> **Purpose**: This register is the single canonical source of truth for every public architectural, security, capability, and competitive pricing claim published across `chatty.personaliai.com`, `docs.chatty.personaliai.com`, `github.com/PersonaliAI/chatty`, and comparison pages. All copywriters, contributors, and CI workflows (`backend/tests/test_claims_register.py`) keep public messaging synchronized with this register.
> **Last Verified**: November 29, 2026
> **Review Cadence**: Quarterly (Next Review: February 2027)

## Governance Principles

1. **Code-Verified**: Every technical claim links directly to an existing, verified file in this repository.
2. **Sourced & Dated**: Every third-party competitor benchmark cites public pricing documentation and a verification date.
3. **Automated CI Guardrail**: `backend/tests/test_claims_register.py` enforces synchronization between `@mcp.tool()` definitions in `backend/app/routers/mcp.py` and this register on every pull request.

---

## 1. Core Architecture & Feature Claims

| Claim | Verified Value | Codebase Source of Truth | Verification Method |
| :--- | :--- | :--- | :--- |
| **Model Context Protocol (MCP) Tools** | **81 FastMCP Tools** across 13 functional categories | [`backend/app/routers/mcp.py`](backend/app/routers/mcp.py), [`frontend/src/components/mcp/McpHub.tsx`](frontend/src/components/mcp/McpHub.tsx) | Automated CI regex count (`test_claims_register.py`): exactly 81 `@mcp.tool()` definitions |
| **Setup & Live Time** | **Under 5 minutes** | [`docker-compose.yml`](docker-compose.yml), [`frontend/public/widget.js`](frontend/public/widget.js) | Median time to crawl 5 pages and embed `<script>` widget |
| **Self-Hosting Model** | **Free Open-Source Software (MIT)** | [`docker-compose.yml`](docker-compose.yml), [`deploy/helm/chatty/`](deploy/helm/chatty/), [`LICENSE`](LICENSE) | Managed-Supabase dual-container profile + Kubernetes Helm chart; user supplies host, Supabase project, and LLM API key |
| **Cryptographic Encryption at Rest** | **Authenticated AES-256-GCM (`v2:`)** + legacy Fernet fallback & zero-downtime key rotation | [`backend/app/core/crypto.py`](backend/app/core/crypto.py) | Unit tests verifying `v2:` AES-256-GCM encryption, `BYOK_ENCRYPTION_PREVIOUS_KEYS` rotation, and fail-closed tamper rejection |
| **Zero AI Foundation Model Training** | **Zero training on customer conversations or documents** | [`backend/plugins/llm_providers.py`](backend/plugins/llm_providers.py), [`backend/plugins/ai_client.py`](backend/plugins/ai_client.py) | Stateless enterprise LLM API inference (Google Vertex AI, OpenAI, Anthropic) + DPA contractual commitment |
| **Voice Agent Technology** | **Native WebRTC Bidirectional Calling** (5 reactive visualizers) | [`backend/app/routers/voice.py`](backend/app/routers/voice.py), [`backend/voice_agent_cli/`](backend/voice_agent_cli/) | LiveKit WebRTC token minting, tenant room isolation, modular pipeline & realtime voice modes |
| **Omnichannel Channels** | **8 Channels** (Web, WhatsApp, Messenger, Instagram, TikTok, Telegram, Twilio SMS, Inbound Email) + Slack escalations | [`backend/app/services/omnichannel/pipeline.py`](backend/app/services/omnichannel/pipeline.py), [`backend/app/routers/webhooks.py`](backend/app/routers/webhooks.py), [`backend/app/routers/email_inbound.py`](backend/app/routers/email_inbound.py) | Live HMAC / token-verified webhook routing and normalized outbound UI adapters |
| **Live Human Takeover** | **Real-Time Helpdesk Inbox & 1-Click AI Pause** | [`backend/app/routers/admin.py`](backend/app/routers/admin.py), [`backend/app/routers/widget.py`](backend/app/routers/widget.py), [`frontend/src/components/inbox-panel.tsx`](frontend/src/components/inbox-panel.tsx) | Authenticated inbox reply, `ai_paused` toggle, SLA tracking, and real-time streaming |
| **E-Commerce & CMS Integration** | **WooCommerce Native Bidirectional Sync & WordPress Plugin** | [`backend/app/routers/woocommerce.py`](backend/app/routers/woocommerce.py), [`backend/app/services/woocommerce_service.py`](backend/app/services/woocommerce_service.py), [`backend/app/routers/wordpress.py`](backend/app/routers/wordpress.py) | Live REST catalog sync, signed webhooks, inventory/order lookup verification |
| **Automated DLP / PII Redaction** | **Real-Time Credit Card, SSN, Token & IBAN Scrubbing** | [`backend/app/services/pii_service.py`](backend/app/services/pii_service.py) | Luhn credit-card validation, SSN, exposed bearer tokens, and ISO 7064 MOD 97 IBAN redaction prior to inference |

---

## 2. Pricing & Capacity Conversion Mapping

| Plan Tier | Monthly Price | Monthly AI Credits | Conversation Equivalent | Storage & Media Quota |
| :--- | :--- | :--- | :--- | :--- |
| **Hobby** | $19 / mo ($15 billed yearly) | 1,000 credits | **≈ ~800 conversations** | 500 MB (250 products) |
| **Standard** | $99 / mo ($79 billed yearly) | 10,000 credits | **≈ ~8,000 conversations** | 2 GB (1,500 products) |
| **Business** | $399 / mo ($319 billed yearly) | 40,000 credits | **≈ ~35,000 conversations** | 10 GB (Unlimited products) |
| **Self-Host (MIT)** | **$0 forever** | Unlimited (BYOK) | **Unlimited** | Bound only by your database disk |

*Note: 1 AI credit covers 1 standard customer question-and-answer cycle including semantic vector retrieval. Hosted subscriptions are processed via Polar.sh Merchant of Record.*

---

## 3. Verified Competitor Benchmarks (Q4 2026 Audit)

| Competitor | Compared Tier | Competitor Price | Chatty Price | Cost Advantage | Feature Advantages | Sourced Reference |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Chatbase** | Hobby Tier | $40 / mo (2,000 msgs) | $19 / mo (~800 chats) | **52% lower cost** ($252/yr saved) | Chatty includes Lead CRM, domain allowlist, and Visual Flows | Official Chatbase Pricing (Oct 2026) |
| **Chatbase** | Standard Tier | $150 / mo (10,000 msgs) | $99 / mo (~8,000 chats) | **34% lower cost** ($612/yr saved) | Chatty includes 81 MCP tools, WooCommerce sync, WebRTC voice | Official Chatbase Pricing (Oct 2026) |
| **Intercom Fin** | Per-Resolution | $39–$115/seat + $0.99/res | $19–$99 flat | **Up to 80% savings** | No per-resolution variable tax; unlimited team seats | Official Intercom Pricing (Oct 2026) |
| **Zendesk AI** | Suite + Advanced AI | $55–$165 / seat / mo + AI add-on | $19–$99 flat | **$1,000s/yr saved** | No per-seat penalty; live in under 5 minutes | Official Zendesk Suite Pricing (Oct 2026) |
| **Crisp** | Unlimited Plan | $95 / mo | $19 / mo Hobby entry | **80% lower entry tier** | Lower entry threshold with open-source self-host option | Official Crisp Pricing (Oct 2026) |
| **Tidio Lyro AI** | Starter + Lyro Packs | $39+ / 50 conversations | $19–$99 flat | **No 50-chat quota cliff** | Predictable flat tiers + full MIT open-source access | Official Tidio Pricing (Oct 2026) |
| **Gorgias** | Ticket-Based | $10–$900 / mo | $19–$99 flat | **Zero holiday overages** | No Q4/holiday ticket surge penalties | Official Gorgias Pricing (Oct 2026) |

---

## 4. Privacy, Legal & Security Commitments

1. **GDPR DPA & Standard Contractual Clauses (SCCs)**: Published at [`https://chatty.personaliai.com/dpa`](https://chatty.personaliai.com/dpa) (source: [`frontend/src/app/(legal)/dpa/page.tsx`](frontend/src/app/(legal)/dpa/page.tsx)).
2. **Sub-processor Directory**: Maintained publicly at [`https://chatty.personaliai.com/subprocessors`](https://chatty.personaliai.com/subprocessors) (source: [`frontend/src/app/(legal)/subprocessors/page.tsx`](frontend/src/app/(legal)/subprocessors/page.tsx)).
3. **Zero AI Foundation Model Training**: Contractually enforced with enterprise LLM API providers (Google Vertex AI, OpenAI, Anthropic) so customer queries, documents, and transcripts are never used to train foundation models.
4. **Encryption at Rest & In Transit**: Authenticated **AES-256-GCM** (`v2:` versioned envelope in `backend/app/core/crypto.py`, with transparent legacy Fernet `gAAAA` decryption and zero-downtime key rotation via `BYOK_ENCRYPTION_PREVIOUS_KEYS`); mandatory TLS 1.3 in transit.
5. **Right to Erasure & Data Portability**: Self-serve GDPR account export (`GET /api/account/gdpr/export`), bot export (`GET /api/admin/gdpr/export`), cascading contact erasure (`DELETE /api/admin/inbox/contacts/{id}`), and full account deletion (`POST /api/account/gdpr/delete`).

---

## 5. Ownership & Review Cadence

- **Owner**: `@PersonaliAI/core` & `@PersonaliAI/docs`
- **Next Scheduled Re-Verification**: February 28, 2027
