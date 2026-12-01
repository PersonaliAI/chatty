# chatty-sdk (Python)

Official Python Server SDK for the **Chatty** Enterprise AI platform.

- **Zero required runtime dependencies** — uses Python stdlib (`hmac`, `hashlib`, `base64`, `json`, `urllib.request`) with optional `httpx` client support.
- **Contact Identity JWT Minting** (`mint_identity_token`, `verify_identity_token`) — pure stdlib RFC 7519 HS256 JWTs matching Chatty's `POST /api/widget/identity` contract (`aud: "chatty:<bot_id>"`, `iss: "chatty-customer"`, `exp <= iat + 300`, scalar-validated `custom_attributes`).
- **Standard Webhooks & Legacy HMAC Verification** (`verify_webhook_signature`, `sign_standard_webhook`) with constant-time `hmac.compare_digest` and `<= 300s` replay protection.
- **Sync & Async Enterprise REST Clients** (`ChattyClient`, `AsyncChattyClient`) with automatic `Idempotency-Key` headers and exponential retry backoff on `429`/`5xx`.

## Installation

```bash
pip install chatty-sdk
# Optional httpx backend:
pip install "chatty-sdk[httpx]"
```

## Quick Start

### 1. Mint a Verified Contact Identity JWT

```python
import os
from chatty_sdk import mint_identity_token

token = mint_identity_token(
    bot_id=os.environ["CHATTY_BOT_ID"],
    signing_secret=os.environ["CHATTY_IDENTITY_SECRET"],
    user_id="usr_42",
    email="jane@acme.com",
    name="Jane Doe",
    custom_attributes={"plan": "enterprise", "seats": 50},
    ttl_seconds=300,
)
```

### 2. Verify Inbound Chatty Webhooks (FastAPI / Flask / Django)

```python
from fastapi import FastAPI, HTTPException, Request
from chatty_sdk import verify_webhook_signature

app = FastAPI()

@app.post("/webhooks/chatty")
async def handle_webhook(request: Request):
    raw_body = await request.body()
    res = verify_webhook_signature(
        raw_body,
        request.headers,
        secret=os.environ["CHATTY_WEBHOOK_SECRET"],
        tolerance_seconds=300,
    )
    if not res.valid:
        raise HTTPException(status_code=401, detail=res.reason)
    return {"ok": True, "scheme": res.scheme}
```

### 3. Synchronous & Asynchronous REST Clients

#### Authentication Token Types

Chatty supports two server-side bearer credentials depending on scope:

| Credential | Prefix | Scope & Supported Operations |
| :--- | :--- | :--- |
| **OAuth Access Token** | `chatty_oat_*` | Full workspace/organization access: multi-bot CRUD (`bots.list`, `bots.create`, `bots.delete`), organizations & audit-chain verification (`orgs.*`), plugins & external MCP servers (`plugins.*`), GDPR export/erasure (`gdpr.*`), and cross-bot leads/knowledge endpoints. |
| **Single-Bot API Key** | `chatty_sk_*` | Scoped to a single bot: bot-level runtime calls (`chat`, `knowledge` upload/list/delete for that bot, `leads.list`, `webhooks`, and reading/updating that bot's config). |

```python
from chatty_sdk import AsyncChattyClient, ChattyClient

# Use an OAuth token (`chatty_oat_*`) for full org/bot/plugin/GDPR access,
# or a single-bot API key (`chatty_sk_*`) for bot-scoped runtime calls.
with ChattyClient(api_key=os.environ["CHATTY_API_KEY"]) as chatty:
    bots = chatty.bots.list()
    chatty.knowledge.upload_text("SLA Policy", "99.99% uptime SLA")
    audit = chatty.orgs.verify_audit_chain("org-uuid")

async with AsyncChattyClient(api_key=os.environ["CHATTY_API_KEY"]) as chatty:
    servers = await chatty.plugins.list_mcp_servers("bot-uuid")
```

## Testing

```bash
pytest tests/test_sdk.py
```
