<div align="center">

<img src="assets/chatty-icon.png" alt="Chatty" width="88" /> <img src="assets/readme-icon.png" alt="Chatty" width="88" />

# Chatty by PersonaliAI — Backend

**FastAPI backend for Chatty — RAG/pgvector chat, 7-channel omnichannel hub, WooCommerce/WordPress sync, LiveKit Voice Agent, and 81-tool FastMCP Server.**

</div>

---

This is the backend service powering Chatty inside the canonical [`PersonaliAI/chatty`](https://github.com/PersonaliAI/chatty) repository. For complete platform documentation, visit [docs.chatty.personaliai.com](https://docs.chatty.personaliai.com) or see [`docs/OPERATIONS.md`](docs/OPERATIONS.md).

## Architecture & Directory Structure

```text
main.py               FastAPI application entrypoint, probes (/health, /ready, /health/deep, /metrics)
pyproject.toml        Ruff, Mypy, Bandit, and Pytest configuration
app/
├── routers/          FastAPI routers (widget, admin, bots, voice, mcp, oauth, webhooks, woocommerce, wordpress, ...)
│   ├── voice.py      LiveKit token minting, room isolation, voice config, & session reset
│   └── mcp.py        Model Context Protocol server (81 FastMCP tools, resources, prompts)
├── services/         Core business logic, omnichannel adapters, multimodal & commerce services
│   ├── omnichannel/  Unified 7-channel pipeline & channel adapters (WhatsApp, Messenger, IG, TikTok, TG, SMS, Email)
│   ├── mcp_voice_service.py   Voice agent configuration, status audit, & embed generation
│   ├── bots_service.py        Bot CRUD, settings, and design
│   ├── pii_service.py         Real-time DLP / PII redaction (cards, SSNs, tokens, IBANs)
│   └── woocommerce_service.py WooCommerce bidirectional catalog sync & order lookup
├── workers/          Durable Redis Streams workers (webhook_worker, campaign_scheduler, event_log_worker)
├── schemas/          Pydantic v2 request/response contracts
└── core/             JWKS Auth, OAuth 2.0 PKCE (chat/read/write/admin), SSRF DNS pinning,
                      AES-256-GCM (v2:) + legacy Fernet secret encryption, metrics & health probes
plugins/              Google/Microsoft/Zoom integrations, RAG pgvector, multi-LLM providers, widget brain
voice_agent_cli/      LiveKit voice agent worker & unit tests
tests/                pytest unit, security, and claims-register verification suite
supabase/migrations/  133 ordered idempotent SQL migrations
scripts/              apply_migrations.py, replay_dead_letter.py, operational CLI tools
```

---

## Security & Encryption Highlights

- **Encryption at Rest (`app/core/crypto.py`)**: Encrypts all new BYOK LLM keys, OAuth tokens, and omnichannel/WAHA secrets with authenticated **AES-256-GCM** (`v2:` envelope) using a 256-bit key derived from `BYOK_ENCRYPTION_KEY`. Legacy Fernet (`gAAAA`) envelopes decrypt transparently, and zero-downtime key rotation is supported via `BYOK_ENCRYPTION_PREVIOUS_KEYS`.
- **Anti-SSRF IP Pinning (`app/core/ssrf.py`)**: All crawlers, Flow Builder webhook actions, and outbound webhooks validate DNS pre-flight, reject RFC 1918/loopback/link-local/metadata IPs, and pin the TCP socket to the validated address.
- **OAuth 2.0 PKCE & API Keys (`app/core/oauth.py`, `app/core/security.py`)**: Unified `chat`, `read`, `write`, `admin` scopes; SHA-256 hashed tokens; constant-time digest verification.
- **Health Probes & Prometheus Metrics (`main.py`, `app/routers/public_api.py`)**:
  - `GET /health` / `GET /health/live` — lightweight liveness probe
  - `GET /ready` / `GET /readyz` / `GET /health/ready` — dependency-aware readiness probe (HTTP 200 / 503)
  - `GET /health/deep` — deep diagnostics protected by `X-Function-Secret`
  - `GET /metrics` — Prometheus text exposition (optionally gated by `METRICS_TOKEN`)

---

## LiveKit Voice Agent Integration

- `POST /api/widget/voice/token` — mints short-lived, tenant-isolated LiveKit participant JWTs without exposing provider secrets.
- `GET /api/bots/{bot_id}/voice` & `PUT /api/bots/{bot_id}/voice` — manages pipeline vs. realtime modes, STT/LLM/TTS providers, 5 reactive visualizers (`wave`, `bar`, `grid`, `radial`, `aura`), and AES-256-GCM encrypted BYOK voice keys.
- `POST /api/widget/voice/reset` — clears session context and rotates room nonces for clean reconnects.
- Container image: `Dockerfile.voice-worker` (non-root `appuser`, pre-fetched Silero VAD & LiveKit turn-detector assets, built-in `HEALTHCHECK`).

---

## FastMCP Server (81 Tools)

Mounted at `/mcp` with OAuth 2.0 PKCE (`chat`, `read`, `write`, `admin` scopes) and API key authentication (`chatty_sk_*`). Exposes **81 verified `@mcp.tool()` tools** across 13 functional categories, live resources (`chatty://bots/{bot_id}/voice-config`, `chatty://dashboard/screenshots`), and guided workflows (`setup-voice-agent`, `audit-and-optimize-bot`, `build-bot-from-brand`).

---

## Local Development

```bash
cd backend
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt pytest ruff mypy bandit pip-audit
cp .env.example .env       # Fill in SUPABASE_*, GEMINI_API_KEY, FUNCTION_SECRET, BYOK_ENCRYPTION_KEY
uvicorn main:app --reload --port 8000
```

Apply database migrations (idempotent):

```bash
python scripts/apply_migrations.py "postgresql://postgres:YOUR_PASSWORD@YOUR_HOST:5432/postgres"
```

---

## Testing, Linting & Security Verification

```bash
python -m compileall -q main.py app plugins voice_agent_cli
ruff check main.py app plugins voice_agent_cli
mypy --config-file pyproject.toml
bandit -c pyproject.toml -r main.py app plugins
BYOK_ENCRYPTION_KEY="kLaaohqu72wbf-6sqsj4_yNq2MYBEREBnQ42qEtwRIk=" \
  python -m pytest tests/ voice_agent_cli/tests/ -q
pip-audit -r requirements.txt
```
