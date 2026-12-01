# Changelog

All notable changes to **Chatty by PersonaliAI** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

---

## [2.4.0] - 2026-12-01

### Added
- **Hybrid Vector + BM25 RAG Engine** (`backend/app/services/hybrid_rag.py` & `20261129000000_enterprise_rag_iam_plugins.sql`): chunked `pgvector` HNSW + PostgreSQL `tsvector` Reciprocal Rank Fusion (RRF) search with non-partial unique indexing and `document_chunks` HNSW upgrade.
- **Enterprise Multi-Tenant IAM, SSO, SCIM 2.0 & Hash-Chained Audit Logs** (`backend/app/services/enterprise_iam.py`, `backend/app/routers/enterprise_iam.py`): organization/workspace RBAC (owner escalation & last-owner protections), DNS-TXT-verified SAML/OIDC SSO domain discovery, RFC 7644 SCIM 2.0 directory provisioning, `SECURITY DEFINER` RLS helpers, and canonical-UTC SHA-256 hash-chained audit verification.
- **Enterprise Plugin & Extensibility Platform** (`backend/app/services/plugin_platform/`, `backend/app/routers/plugin_platform.py`): versioned `chatty-plugin.json` manifest validation, SSRF-pinned **External MCP Client** for bot runtime tools, bot-scoped Pluggable `ChannelAdapter` Registry + Generic Bidirectional Channel API, out-of-process Lifecycle Hook Runner, and External Knowledge Base (RAG) connector.
- **Official Server SDKs & Developer CLI** (`sdks/node/`, `sdks/python/`, `sdks/cli/`): `@personaliai/chatty-node` v1.0.0, `chatty-sdk` (Python) v1.0.0, and `@personaliai/chatty-cli` v1.0.0 for HS256 Contact Identity JWT minting, Standard Webhooks verification, config-as-code `bot pull/push`, and manifest/template validation.
- **Authoritative API Contracts**: exported OpenAPI 3.1.0 (`backend/specs/openapi.json`, 368 paths) and AsyncAPI 3.0.0 (`backend/specs/asyncapi-sse.yaml`, 6 channels).
- **Kubernetes Enterprise Helm Chart** (`deploy/helm/chatty/`): production manifests covering API (with HPA), Frontend, opt-in Automation Workers, LiveKit Voice Worker, PodDisruptionBudgets, NetworkPolicies, Ingress, ConfigMap/External-Secret support, and Prometheus `ServiceMonitor`.
- **Supply Chain & Release Automation** (`.github/workflows/release.yml`): automated multi-arch (`linux/amd64`, `linux/arm64`) GHCR publishing for `chatty-api`, `chatty-frontend`, and `chatty-voice-worker` with CycloneDX SBOM generation (`anchore/sbom-action`) and SLSA build provenance attestation (`actions/attest-build-provenance`).
- **Enterprise CI Security Gates**: pinned Gitleaks (`v8.24.2`) with `.gitleaks.toml`, Ruff/Mypy/Bandit via `backend/pyproject.toml`, blocking `pip-audit` & `npm audit --audit-level=high`, Hadolint + Trivy FS/IaC scans, `voice_agent_cli/tests/`, `chatty-react` SDK CI, and `docs` CI workflow.
- **Local DevEx Tooling**: root `Makefile`, `.pre-commit-config.yaml`, and `backend/pyproject.toml`.
- **OSS Governance & Legal Compliance Suite**: `GOVERNANCE.md`, `MAINTAINERS.md`, `ROADMAP.md`, `SUPPORT.md`, `NOTICE`, `THIRD_PARTY_LICENSES.md`, `docs/adr/0001-enterprise-architecture.md`, RFC 9116 `/.well-known/security.txt`, and expanded GDPR Sub-processor Registry.
- **Prometheus Metrics & Enterprise Health Probes**: `/metrics` (with optional `METRICS_TOKEN`), `/health/live`, `/health/ready`, `/readyz` (HTTP 503 when unhealthy), and `/health/deep`.

### Security
- **Cryptographic Secret Storage**: upgraded `app/core/crypto.py` to fail-closed authenticated **AES-256-GCM** (`v2:` envelope) with transparent legacy Fernet (`gAAAA`) decryption and zero-downtime key rotation via `BYOK_ENCRYPTION_PREVIOUS_KEYS`.
- **Fail-Closed Payment, Webhook & OAuth 2.1 Hardening**: server-side gateway verification on `/payments/return`, fail-closed signatures + 300s replay validation across Stripe/Polar/LemonSqueezy/PayPal/Twilio/Slack/Meta/TikTok/Telegram/WAHA/Resend, RFC 8707 `resource` & fail-closed OAuth DCR, MCP privilege-escalation & single-bot API key isolation fixes, CGNAT & redirect-pinned SSRF, principal-scoped idempotency, strict signed/credentialed booking authorization, and zero primary-origin `new Function()` / wildcard `postMessage` / open redirects in frontend.

### Changed
- **SDK & Widget Modernization**: modularized `@personaliai/react-widget` v0.3.0 (root entry 1.63 KB gzip, npm tarball 195.7 kB), reduced standalone `chatty-app.css` by 58.9%, unified SSE/identity/push contracts across iOS (`v1.2.0`), Android (`v1.2.3`), Flutter (`v0.1.0`), React Native (`v1.3.0`), and WordPress (`v1.3.0`), and enabled Groq + full BYOK tool-calling parity.
- **Container & Compose Hardening**: fixed `frontend/Dockerfile` patch-package ordering (`COPY patches ./patches` before `npm ci`), added `frontend/.dockerignore`, added explicit `HEALTHCHECK`s and non-root `/usr/sbin/nologin` users across all Dockerfiles, added Redis authentication and WAHA lock-down defaults in `docker-compose.yml`, and synced `NEXT_PUBLIC_POLAR_PORTAL_URL`.
- **Documentation Consolidation**: merged duplicate `claims.md` into `CLAIMS_REGISTER.md`, removed abandoned Mintlify `frontend/docs/` and drifted subsystem `DOCUMENTATION.md` copies, and aligned all MDX documentation guides with the live codebase.

### Removed
- Removed orphaned nested `.github/` folders in `backend/` and `frontend/`, legacy mirroring scripts (`verify-public-mirror.py`, `mirror-to-personaliai.sh`), IDE workspace file (`_personaliai.code-workspace`), duplicate `claims.md`, `public/chatty-app.global.js`, `public/demo_video_stage.html`, and proprietary `gsap` frontend dependency.

---

## [2.3.0] - 2026-10-29

### Added
- **Polar.sh Billing Integration**: migrated primary billing & merchant-of-record webhooks to Polar.sh (`POST /webhook/polar`, Standard Webhooks verification) alongside `NEXT_PUBLIC_POLAR_PORTAL_URL`.
- **81-Tool FastMCP Server**: expanded Model Context Protocol control plane to 81 verified tools across 13 categories plus live resources and guided prompts, protected by OAuth 2.0 PKCE (`chat`, `read`, `write`, `admin` scopes) and API keys.
- **React SDK (`@personaliai/react-widget` v0.3.0)**: headless streaming chat hooks, modular `./chat`, `./voice`, and `./cards` entrypoints, and standalone Shadow DOM bundle hardening.
- **Standard Webhooks Outbound Signatures**: emit `webhook-id`, `webhook-timestamp`, and `webhook-signature` (`v1,<base64>`) alongside legacy `X-Chatty-Signature`.
- **7-Channel Omnichannel Hub**: unified WhatsApp Cloud API, Facebook Messenger, Instagram Direct, TikTok Business Messaging, Telegram Bot, Twilio Two-Way SMS (with TCPA opt-out), and Inbound Email into a single live helpdesk inbox.
- **Campaign Delivery Ledger & Durable Workers**: atomic Redis scheduling leases, recipient frequency-cap keys, quiet hours, and dead-letter replay tooling.

### Security
- Enforced strict URL sanitization, HTML sanitization, anti-SSRF DNS-pinning across crawlers and outbound webhooks, and visitor identity JWT hardening.
- Published live GDPR Data Processing Addendum (`/dpa`) and Sub-processor Registry (`/subprocessors`).

---

## [2.2.0] - 2026-09-15

### Added
- **LiveKit WebRTC Voice Agent**: bidirectional sub-second voice studio with 5 reactive visualizers (`wave`, `bar`, `grid`, `radial`, `aura`), modular STT/LLM/TTS pipelines, multimodal realtime mode, and dedicated `Dockerfile.voice-worker`.
- **WooCommerce & WordPress Native Sync**: 1-click WooCommerce OAuth/REST catalog synchronization, real-time signed webhooks, order lookup verification, and official GPL-2.0 WordPress plugin (`[chatty_widget]` / `[personaliai_chat]`).
- **Next.js 16 & React 19 Upgrade**: upgraded frontend to Next.js 16, React 19, Tailwind CSS v4, and deterministic Playwright CI checks.

---

## [2.1.0] - 2026-08-31

### Added
- **Granular Per-Member RBAC Permissions**: individually grantable dashboard tab permissions for `owner`, `admin`, and `agent` roles.
- **Native Mobile SDK Voice Calling**: `ChattyVoiceCallView` / `ChattyVoiceCallScreen` across iOS, Android, Flutter, and React Native SDKs.
- **Visual Flow Builder & AI Flow Copilot**: node-based conversation designer (`@xyflow/react`) with time-conditional routing, deterministic dry-runs, and SSRF-safe webhook execution.

---

## [2.0.0] - 2026-07-07

### Added
- **Public API v1 Security Hardening**: per-key scopes (`chat`, `read`, `write`, `admin`), CIDR IP allowlists, sliding-window rate limits, and immutable audit logs.
- **90+ Language Auto-Mirroring**: expanded multilingual detection and forced response-language controls.
- **BYOK Multi-Provider LLM Support**: per-bot Gemini, OpenAI, Anthropic, and OpenRouter inference with encrypted key storage.

---

## [1.0.0] - 2026-05-20

### Added
- Initial open-source release of **Chatty by PersonaliAI**: FastAPI + Next.js + Supabase `pgvector` RAG chatbot platform, Shadow DOM embeddable widget, live inbox, lead CRM, calendar booking, and Docker Compose self-hosting.
