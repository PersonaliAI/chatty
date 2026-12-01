# Reference Architecture Blueprint — B2B SaaS Support (CloudFlow)

> **Note:** This document is a **reference architecture blueprint and evaluation rubric** for deploying Chatty in a B2B SaaS product and docs environment. It is not a customer testimonial and does not report production customer telemetry.

## Recommended Configuration

- **Starter Template:** [`templates/saas-customer-support.json`](../../templates/saas-customer-support.json)
- **Channels:** In-app `@personaliai/react-widget` (with Verified Contact Identity JWT + `custom_attributes`), Public Help Center (`/kb/{botId}`), Slack escalation, MCP admin automation
- **Required Enterprise Security Controls:**
  - Pass server-minted HS256 Contact Identity JWTs (`aud: "chatty:{bot_id}"`, `iss: "chatty-customer"`, TTL <= 300s) for logged-in SaaS users.
  - Scope CI/agent automation keys to single-bot least-privilege scopes (`read` or `write`) with IP allowlists.
  - Verify Standard Webhooks signatures (`webhook-id`, `webhook-timestamp`, `webhook-signature`) on downstream CRM/Jira/Linear listeners.

## Pre-Production Verification Checklist

| Dimension | Target | Verification Method |
|---|---|---|
| Docs RAG accuracy (hybrid vector + BM25) | Top-5 recall >= 90% | Evaluation query set against crawled docs |
| Authenticated session isolation | 0 cross-user transcript leaks | Identity switch & logout E2E suite |
| Human-agent handoff latency | Live SSE delivery < 2s | Inbox workspace deterministic E2E |
| Widget payload budget | < 150 KB gzip (text-only) | Bundle analyzer in CI |
