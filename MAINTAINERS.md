# Maintainers

This file lists the active maintainers and steward teams for **Chatty by PersonaliAI**, aligned with [`.github/CODEOWNERS`](.github/CODEOWNERS) and [GOVERNANCE.md](GOVERNANCE.md).

---

## Core Steering Maintainers (`@PersonaliAI/core`)

| Team / Handle | Focus Areas | Contact |
|---|---|---|
| `@PersonaliAI/core` | Overall architecture, release management, OSS governance, licensing | GitHub Discussions / `@PersonaliAI/core` |

---

## Subsystem Teams

| GitHub Team | Owned Paths | Primary Responsibilities |
|---|---|---|
| `@PersonaliAI/backend` | `backend/`, `backend/app/`, `backend/plugins/` | FastAPI API, RAG/pgvector engine, omnichannel router, FastMCP server, SQL migrations, LiveKit voice worker |
| `@PersonaliAI/frontend` | `frontend/`, `frontend/packages/chatty-react/` | Next.js 16 dashboard, Visual Flow Builder, embeddable Shadow DOM widget, `@personaliai/react-widget` SDK |
| `@PersonaliAI/security` | `SECURITY.md`, `.gitleaks.toml`, `backend/app/core/{crypto,security,oauth,ssrf,permissions}.py`, `plugins/` | Private vulnerability response, cryptography, OAuth/PKCE, SSRF defenses, RBAC, dependency/SAST gates |
| `@PersonaliAI/infra` | `Dockerfile*`, `docker-compose.yml`, `render.yaml`, `deploy/helm/`, `.github/workflows/`, `Makefile` | Container hardening, Helm chart, CI/CD pipelines, SBOM & SLSA provenance, Cloud Run operations |
| `@PersonaliAI/sdks` | `sdks/` (Android, Flutter, iOS, React Native) | Native mobile SDKs, WebRTC voice integration, release parity |
| `@PersonaliAI/integrations` | `integrations/` (WordPress plugin, Voice Agent docs) | WordPress / WooCommerce plugin, external channel adapters |
| `@PersonaliAI/docs` | `docs/`, `README.md`, `CLAIMS_REGISTER.md`, `*.md` | Documentation portal (`docs.chatty.personaliai.com`), API reference, claims verification |

---

## Dedicated Escalation Contacts

- **Security Vulnerabilities**: Report privately via [GitHub Security Advisories](https://github.com/PersonaliAI/chatty/security/advisories/new) or `security@personaliai.com` (see [SECURITY.md](SECURITY.md)).
- **Code of Conduct Reports**: Report confidentially to `conduct@personaliai.com` (see [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)).
- **Privacy / GDPR / DPA Inquiries**: Contact `privacy@personaliai.com`.
- **Commercial / Enterprise Support**: Contact `support@personaliai.com` (see [SUPPORT.md](SUPPORT.md)).

---

## Emeritus Maintainers

*No emeritus maintainers listed yet.*
