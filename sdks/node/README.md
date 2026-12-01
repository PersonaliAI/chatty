# @personaliai/chatty-node

Official zero-runtime-dependency Node.js / TypeScript Server SDK for the **Chatty** Enterprise AI platform.

- **Node.js 18+ native** (`node:crypto`, global `fetch`, `AbortController`) — zero runtime dependencies.
- **Dual ESM + CommonJS** with full strict TypeScript declarations.
- **Contact Identity JWT Minting** (`mintIdentityToken`, `verifyIdentityToken`) matching Chatty's `POST /api/widget/identity` contract (`aud: "chatty:<botId>"`, `iss: "chatty-customer"`, `exp <= iat + 300`, scalar-validated `custom_attributes`).
- **Standard Webhooks & Legacy HMAC Verification** (`verifyWebhookSignature`, `signStandardWebhook`) with constant-time comparison (`crypto.timingSafeEqual`) and `<= 300s` replay protection.
- **Typed Enterprise REST Client** (`ChattyServerClient`) with automatic `Idempotency-Key` headers, exponential backoff on `429`/`5xx`, and `AbortController` timeouts.

## Installation

```bash
npm install @personaliai/chatty-node
```

## Quick Start

### 1. Mint a Verified Contact Identity JWT (Server-Side)

```ts
import { mintIdentityToken } from "@personaliai/chatty-node";

const identityToken = mintIdentityToken({
  botId: process.env.CHATTY_BOT_ID!,
  signingSecret: process.env.CHATTY_IDENTITY_SECRET!,
  userId: "usr_42",
  email: "jane@acme.com",
  name: "Jane Doe",
  avatarUrl: "https://cdn.acme.com/avatars/jane.png",
  customAttributes: {
    plan: "enterprise",
    seats: 50,
    vip: true,
  },
  ttlSeconds: 300,
});
```

### 2. Verify Inbound Chatty Webhooks (Standard Webhooks & Legacy)

Always verify against the **exact raw body bytes** before JSON parsing:

```ts
import { verifyWebhookSignature } from "@personaliai/chatty-node";

// Express example with express.raw({ type: "application/json" })
app.post("/webhooks/chatty", express.raw({ type: "application/json" }), (req, res) => {
  const result = verifyWebhookSignature({
    rawBody: req.body,
    headers: req.headers,
    secret: process.env.CHATTY_WEBHOOK_SECRET!,
    toleranceSeconds: 300,
  });

  if (!result.valid) {
    return res.status(401).json({ error: result.reason });
  }

  const event = JSON.parse(req.body.toString("utf8"));
  console.log("Verified Chatty webhook:", result.scheme, event.event);
  return res.status(200).json({ ok: true });
});
```

### 3. Enterprise Server REST Client

#### Authentication Token Types

Chatty supports two server-side bearer credentials depending on scope:

| Credential | Prefix | Scope & Supported Operations |
| :--- | :--- | :--- |
| **OAuth Access Token** | `chatty_oat_*` | Full workspace/organization access: multi-bot CRUD (`bots.list`, `bots.create`, `bots.delete`), organizations & audit-chain verification (`orgs.*`), plugins & external MCP servers (`plugins.*`), GDPR export/erasure (`gdpr.*`), and cross-bot leads/knowledge endpoints. |
| **Single-Bot API Key** | `chatty_sk_*` | Scoped to a single bot: bot-level runtime calls (`chat`, `knowledge` upload/list/delete for that bot, `leads.list`, `webhooks`, and reading/updating that bot's config). |

```ts
import { ChattyServerClient } from "@personaliai/chatty-node";

// Use an OAuth token (`chatty_oat_*`) for full org/bot/plugin/GDPR access,
// or a single-bot API key (`chatty_sk_*`) for bot-scoped runtime calls.
const chatty = new ChattyServerClient({
  apiKey: process.env.CHATTY_API_KEY!, // e.g. "chatty_oat_..." or "chatty_sk_..."
  baseUrl: "https://api.chatty.personaliai.com",
  timeoutMs: 15_000,
});

// Bots CRUD
const bots = await chatty.bots.list();
const bot = await chatty.bots.create({ name: "Enterprise Support Bot" });
await chatty.bots.update(bot.id, { strict_mode: true });

// Knowledge base
await chatty.knowledge.uploadText({
  name: "SLA Policy",
  content: "Enterprise workspaces receive a 99.99% uptime SLA.",
});
await chatty.knowledge.crawlUrl({ url: "https://docs.acme.com/security" });

// Leads & Webhooks
const leads = await chatty.leads.list({ limit: 50 });
const hook = await chatty.webhooks.create({
  url: "https://hooks.acme.com/chatty",
  events: ["lead.created", "meeting.booked"],
});

// GDPR & Organization Hash-Chained Audit Verification
await chatty.gdpr.exportContact({ botId: bot.id });
const orgs = await chatty.orgs.list();
const audit = await chatty.orgs.verifyAuditChain(orgs.organizations[0].id);

// Plugins & External MCP Servers
await chatty.plugins.addMcpServer(bot.id, {
  name: "ERP MCP",
  url: "https://mcp.acme.com/v1",
  auth_type: "bearer",
  auth_secret: process.env.ERP_MCP_TOKEN,
  allowed_tools: ["lookup_order"],
});
```

## Testing

```bash
npm test
```
