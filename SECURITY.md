# Security Policy

## Reporting a Vulnerability

**Please do NOT open a public GitHub issue or pull request for security vulnerabilities.**

Report vulnerabilities privately using either of our dedicated channels:

1. **GitHub Private Vulnerability Reporting (Preferred)**:
   - Open the [**Security** tab](https://github.com/PersonaliAI/chatty/security) of `PersonaliAI/chatty`
   - Click **Report a vulnerability** (`https://github.com/PersonaliAI/chatty/security/advisories/new`)
   - Provide reproduction steps, affected version/commit, and impact assessment
2. **Direct Security Email**:
   - Email [`security@personaliai.com`](mailto:security@personaliai.com)

### RFC 9116 (`/.well-known/security.txt`)

Chatty follows [RFC 9116](https://www.rfc-editor.org/rfc/rfc9116) for standardized vulnerability disclosure metadata on hosted deployments (`https://chatty.personaliai.com/.well-known/security.txt` and `https://api.chatty.personaliai.com/.well-known/security.txt`):

```text
Contact: mailto:security@personaliai.com
Contact: https://github.com/PersonaliAI/chatty/security/advisories/new
Policy: https://github.com/PersonaliAI/chatty/blob/main/SECURITY.md
Preferred-Languages: en
Canonical: https://chatty.personaliai.com/.well-known/security.txt
```

### Response Timeline

| Stage | Target SLA |
|---|---|
| Initial acknowledgment | **48 hours** |
| Triage & CVSS severity assessment | **7 days** |
| Patch development (Critical / High) | Expedited priority — typically within **7–14 days** |
| Coordinated public disclosure & advisory | **90 days** after initial report, or upon patch release |

We follow coordinated disclosure and will never take legal action against security researchers acting in good faith.

---

## Supported Versions & LTS Security Backport Policy

Chatty follows [Semantic Versioning 2.0.0](https://semver.org/). Security fixes are actively maintained and backported to **both the current minor release line and the immediately preceding minor release line**:

| Release Line | Support Status | Security Backports |
|---|---|---|
| `main` (development) | Active | Immediate |
| `2.3.x` (Current minor) | **Supported** | Active security & critical bug fixes |
| `2.2.x` (Previous minor — LTS window) | **Security fixes only** | Backported Critical & High CVEs until `2.4.0` release |
| `< 2.2.0` | End of life | Unsupported — upgrade to `2.3.x` |

---

## Scope

### In Scope

- **Authentication & authorization** — Supabase Auth JWKS verification (`app/core/deps.py`), API key hashing (`chatty_sk_*`), and RBAC (`owner` / `admin` / `agent` roles with per-tab permissions)
- **API security** — All FastAPI endpoints under `/api/`, `/webhook/`, `/oauth/`, and `/mcp`
- **Widget origin & visitor identity verification** — JWT-signed widget origin tokens (`FUNCTION_SECRET`) and server-minted customer identity JWTs
- **MCP OAuth 2.0 server** — Authorization Code flow with mandatory PKCE S256 (RFC 7636), operator-gated Dynamic Client Registration (RFC 7591), Authorization Server Metadata (RFC 8414), and scoped token enforcement
- **Secret encryption at rest** — Authenticated **AES-256-GCM** (`v2:` envelope) encryption for BYOK LLM keys, OAuth tokens, and omnichannel/WAHA secrets, plus transparent backward-compatible legacy **Fernet** (`gAAAA`) decryption
- **Data isolation** — Supabase PostgreSQL Row-Level Security (RLS) policies and tenant-scoped queries
- **Webhook signature verification** — Polar.sh Standard Webhooks, Meta WhatsApp/Messenger/Instagram (`X-Hub-Signature-256`), TikTok timestamped HMAC, Telegram secret token, Twilio signature, Slack request signature, WooCommerce HMAC, and outbound Standard Webhooks (`webhook-id`, `webhook-timestamp`, `webhook-signature`) + legacy `X-Chatty-Signature`
- **File upload validation & sanitization** — Streaming 20 MB upload ceiling, HTML/URL sanitization in web & React SDK widgets
- **Outbound request filtering** — Anti-SSRF DNS-pinning firewall (`app/core/ssrf.py`) blocking private/loopback/link-local/metadata IP ranges across crawlers, Flow Builder webhook nodes, and outbound webhooks
- **Container & Kubernetes supply chain** — Dockerfiles, `docker-compose.yml`, `deploy/helm/chatty/`, CI/CD workflows

### Out of Scope

- Third-party managed services (Supabase, Google Cloud / Vertex AI, Polar.sh, LiveKit, Meta, Twilio, Resend, Upstash) — report directly to those vendors
- Social engineering or phishing against project maintainers
- Volumetric denial-of-service (DoS/DDoS) attacks against hosted infrastructure
- Self-hosted deployment misconfigurations (e.g., exposed `.env` files, missing TLS termination, disabled authentication)

---

## Security Architecture

### Authentication & Access Control

- **Supabase Auth (JWKS)** verifies user JWTs asymmetrically via rotating public keys.
- **Row-Level Security (RLS)** protects multi-tenant PostgreSQL tables; `SUPABASE_SECRET_KEY` is strictly server-side and never exposed to browsers.
- **Role-Based Access Control (RBAC)** enforces `owner`, `admin`, and `agent` roles with granular per-tab permissions.
- **Scoped API Keys & OAuth 2.0 Tokens** (`app/core/oauth.py` & `app/core/security.py`) store only SHA-256 hashes, compare digests in constant time (`hmac.compare_digest`), and share a unified scope model: **`chat`**, **`read`**, **`write`**, and **`admin`**.

### MCP OAuth 2.0 Server

- **Authorization Code + PKCE (`S256`)** (RFC 7636) — mandatory for public MCP clients.
- **Operator-Gated Dynamic Client Registration** (RFC 7591) — fails closed unless `OAUTH_DCR_INITIAL_ACCESS_TOKEN` is explicitly provisioned; redirect hosts can be restricted via `OAUTH_DCR_ALLOWED_REDIRECT_HOSTS`.
- **Metadata Discovery** (RFC 8414 & RFC 9728) — served at `/.well-known/oauth-authorization-server` and `/.well-known/oauth-protected-resource/mcp`.
- **Unified Scopes** — `chat`, `read`, `write`, `admin`.

### Encryption at Rest & Key Rotation (`backend/app/core/crypto.py`)

- **New Ciphertexts (`v2:` Envelope)**: Customer-supplied BYOK LLM API keys, OAuth refresh/access tokens, and omnichannel/WAHA secrets are encrypted with authenticated **AES-256-GCM** (`v2:<base64url(nonce_12B || ciphertext || tag_16B)>`) using a 256-bit key derived via SHA-256 from `BYOK_ENCRYPTION_KEY`.
- **Backward-Compatible Decryption**: Legacy **Fernet** (`gAAAA`) tokens are transparently decrypted so existing deployments upgrade seamlessly without data loss. Tampered or corrupted `v2:` or `gAAAA` payloads always raise `ValueError` (fail-closed).
- **Zero-Downtime Key Rotation**: Set `BYOK_ENCRYPTION_PREVIOUS_KEYS` (comma-separated) when rotating `BYOK_ENCRYPTION_KEY`; new writes immediately use the primary key while existing secrets remain readable across all configured keys.
- **Fail-Closed Startup/Runtime**: Missing `BYOK_ENCRYPTION_KEY` raises `RuntimeError` — there is no hardcoded or default encryption key.

### Network & Application Hardening

- **Anti-SSRF IP Pinning** (`app/core/ssrf.py`): Resolves DNS pre-flight, blocks RFC 1918, loopback, link-local, unique-local IPv6, and cloud metadata (`169.254.169.254`) ranges, disables unsafe redirects, and pins TCP connections to the validated IP to prevent DNS rebinding.
- **Distributed Rate Limiting**: Fixed/sliding-window rate limiter backed by Upstash Redis REST API with automatic in-memory fallback.
- **Security Headers Middleware**: Strict Content-Security-Policy, HSTS, `X-Content-Type-Options: nosniff`, `X-Frame-Options`, and `X-Request-ID` audit correlation.
- **PII Scrubber (DLP)** (`app/services/pii_service.py`): Redacts Luhn-verified credit cards, SSNs, exposed Bearer/API tokens, and ISO 7064 IBAN numbers prior to LLM inference.
- **Protected Operational Endpoints**: `/health/deep` requires `X-Function-Secret`; `/metrics` supports bearer/header authentication via `METRICS_TOKEN`.

---

## Credential Management

| Secret | Purpose | Rotation Guidance |
|---|---|---|
| `SUPABASE_SECRET_KEY` | Server-side Supabase service access | Rotate in Supabase Dashboard → Settings → API |
| `FUNCTION_SECRET` | Signs widget origin JWTs & OAuth state; gates `/cron/*`, `/admin/*`, `/health/deep` | Generate via `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
| `BYOK_ENCRYPTION_KEY` | Primary key for AES-256-GCM (`v2:`) encryption at rest | Move old key into `BYOK_ENCRYPTION_PREVIOUS_KEYS`, set new primary key, re-encrypt records, then retire old key |
| `GEMINI_API_KEY` | Default LLM provider credential | Rotate via [Google AI Studio](https://aistudio.google.com/apikey) |
| `POLAR_WEBHOOK_SECRET` | Verifies Polar.sh billing webhook signatures | Rotate in Polar.sh Dashboard → Webhooks |
| `METRICS_TOKEN` | Authenticates Prometheus scrapes on `GET /metrics` | Rotate in secret manager & Prometheus `ServiceMonitor` secret |

Never commit `.env`, `.env.local`, `env.yaml`, or service-account JSON keys. Use Google Secret Manager, HashiCorp Vault, AWS Secrets Manager, or Kubernetes External Secrets in production.

---

## Automated Supply Chain & CI Security Controls

| Control | Implementation | Cadence |
|---|---|---|
| **Dependabot** (`.github/dependabot.yml`) | Watches `pip` (`/backend`, `/backend/voice_agent_cli`), `npm` (`/frontend`, `/frontend/packages/chatty-react`), `docker` (`/backend`, `/frontend`), and `github-actions` | Weekly |
| **Dependency Audits** (`.github/workflows/ci.yml`) | Blocking `pip-audit -r requirements.txt` and `npm audit --audit-level=high` | Every push / PR |
| **SAST & Type Safety** | CodeQL (`python`, `javascript-typescript`), Bandit, Ruff, Mypy | Every push / PR & weekly |
| **Secret Scanning** (`.github/workflows/secret-scan.yml`) | Pinned Gitleaks `v8.24.2` with `.gitleaks.toml` scanning full PR ranges + weekly full-history audit | Every push / PR & weekly |
| **Container & IaC Scanning** | Hadolint + Trivy filesystem & misconfiguration scans | Every push / PR |
| **SBOM & SLSA Provenance** (`.github/workflows/release.yml`) | CycloneDX SBOMs (`anchore/sbom-action`) + SLSA build provenance (`actions/attest-build-provenance`) for all multi-arch GHCR images | Every `v*.*.*` release |

---

## Self-Hosting Hardening Checklist

- Terminate TLS 1.3 at your reverse proxy or Kubernetes Ingress (`deploy/helm/chatty/`).
- Set `CHATTY_BACKEND_URL`, `CHATTY_FRONTEND_URL`, and `ALLOWED_ORIGINS` to your exact HTTPS domains.
- If enabling `--profile automation` in Docker Compose, set a strong `REDIS_PASSWORD` (unauthenticated Redis is disabled by default).
- If enabling `--profile waha`, set a strong `WAHA_API_KEY` and keep `WAHA_DASHBOARD_ENABLED=False` and `WAHA_SWAGGER_ENABLED=False`.
- Restrict each bot's `allowed_domains` list and configure `METRICS_TOKEN` before exposing Prometheus endpoints.
- Keep `OAUTH_DCR_INITIAL_ACCESS_TOKEN` unset unless you explicitly require RFC 7591 Dynamic Client Registration.
