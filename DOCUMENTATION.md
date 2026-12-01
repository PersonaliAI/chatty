# Chatty Documentation Index

Canonical technical documentation for **Chatty by PersonaliAI** lives in the [`docs/`](docs/) portal (`chatty-docs`), published live at **[docs.chatty.personaliai.com](https://docs.chatty.personaliai.com)**.

This root index maps every major topic directly to its single source of truth so documentation never drifts across copies.

---

## Primary Documentation Portal (`docs/`)

| Topic | Live URL | Repository Source |
|---|---|---|
| **Introduction & Quickstart** | [docs.chatty.personaliai.com/quickstart](https://docs.chatty.personaliai.com/quickstart) | [`docs/src/app/(docs)/quickstart/page.mdx`](docs/src/app/(docs)/quickstart/page.mdx) |
| **System Architecture** | [docs.chatty.personaliai.com/architecture](https://docs.chatty.personaliai.com/architecture) | [`docs/src/app/(docs)/architecture/page.mdx`](docs/src/app/(docs)/architecture/page.mdx) |
| **Security & Privacy** | [docs.chatty.personaliai.com/security](https://docs.chatty.personaliai.com/security) | [`docs/src/app/(docs)/security/page.mdx`](docs/src/app/(docs)/security/page.mdx) |
| **Self-Hosting & Cloud Deploy** | [docs.chatty.personaliai.com/guides/self-hosting](https://docs.chatty.personaliai.com/guides/self-hosting) | [`docs/src/app/(docs)/guides/self-hosting/page.mdx`](docs/src/app/(docs)/guides/self-hosting/page.mdx) |
| **81-Tool FastMCP Server** | [docs.chatty.personaliai.com/guides/mcp](https://docs.chatty.personaliai.com/guides/mcp) | [`docs/src/app/(docs)/guides/mcp/page.mdx`](docs/src/app/(docs)/guides/mcp/page.mdx) |
| **Webhooks Reference** | [docs.chatty.personaliai.com/guides/webhooks](https://docs.chatty.personaliai.com/guides/webhooks) | [`docs/src/app/(docs)/guides/webhooks/page.mdx`](docs/src/app/(docs)/guides/webhooks/page.mdx) |
| **7-Channel Omnichannel Hub** | [docs.chatty.personaliai.com/guides/omnichannel](https://docs.chatty.personaliai.com/guides/omnichannel) | [`docs/src/app/(docs)/guides/omnichannel/page.mdx`](docs/src/app/(docs)/guides/omnichannel/page.mdx) |
| **WooCommerce Integration** | [docs.chatty.personaliai.com/guides/woocommerce](https://docs.chatty.personaliai.com/guides/woocommerce) | [`docs/src/app/(docs)/guides/woocommerce/page.mdx`](docs/src/app/(docs)/guides/woocommerce/page.mdx) |
| **WordPress Plugin** | [docs.chatty.personaliai.com/guides/wordpress](https://docs.chatty.personaliai.com/guides/wordpress) | [`docs/src/app/(docs)/guides/wordpress/page.mdx`](docs/src/app/(docs)/guides/wordpress/page.mdx) |
| **LiveKit Voice Agent** | [docs.chatty.personaliai.com/guides/voice-agent](https://docs.chatty.personaliai.com/guides/voice-agent) | [`docs/src/app/(docs)/guides/voice-agent/page.mdx`](docs/src/app/(docs)/guides/voice-agent/page.mdx) |
| **React & Mobile SDKs** | [docs.chatty.personaliai.com/guides/react-sdk](https://docs.chatty.personaliai.com/guides/react-sdk) | [`docs/src/app/(docs)/guides/react-sdk/page.mdx`](docs/src/app/(docs)/guides/react-sdk/page.mdx) |
| **REST API Reference** | [docs.chatty.personaliai.com/api-reference](https://docs.chatty.personaliai.com/api-reference) | [`docs/src/app/(docs)/api-reference/`](docs/src/app/(docs)/api-reference/) |
| **Platform Changelog** | [docs.chatty.personaliai.com/changelog](https://docs.chatty.personaliai.com/changelog) | [`docs/src/app/(docs)/changelog/page.mdx`](docs/src/app/(docs)/changelog/page.mdx) |

---

## Engineering, Operations & Governance References

| Document | Purpose |
|---|---|
| [`README.md`](README.md) | Overview, 5-minute Docker Compose quickstart, and environment reference |
| [`backend/README.md`](backend/README.md) | FastAPI backend architecture, Voice Agent, MCP, and local pytest commands |
| [`frontend/README.md`](frontend/README.md) | Next.js 16 dashboard, Shadow DOM widget, and `@personaliai/react-widget` SDK |
| [`backend/docs/OPERATIONS.md`](backend/docs/OPERATIONS.md) | Production operations runbook, Redis Streams workers, Cloud Run & Kubernetes deployment |
| [`backend/DEPLOY_CLOUD_RUN.md`](backend/DEPLOY_CLOUD_RUN.md) | Google Cloud Run deployment with Cloud Build `$SHORT_SHA` images & Secret Manager |
| [`deploy/helm/chatty/`](deploy/helm/chatty/) | Production Kubernetes Helm chart (API, Frontend, Workers, HPA, PDB, NetworkPolicy, ServiceMonitor) |
| [`docs/adr/0001-enterprise-architecture.md`](docs/adr/0001-enterprise-architecture.md) | Architecture Decision Record 0001 (Managed Supabase, AES-256-GCM, Supply Chain) |
| [`SECURITY.md`](SECURITY.md) | Vulnerability disclosure, LTS backport policy, OAuth scopes, and encryption specification |
| [`CLAIMS_REGISTER.md`](CLAIMS_REGISTER.md) | CI-verified public architectural, security, and pricing claims |
| [`GOVERNANCE.md`](GOVERNANCE.md) & [`MAINTAINERS.md`](MAINTAINERS.md) | Open-source governance model, RFC/ADR process, and CODEOWNERS teams |
| [`THIRD_PARTY_LICENSES.md`](THIRD_PARTY_LICENSES.md) & [`NOTICE`](NOTICE) | License boundaries (MIT core, GPL-2.0 WordPress submodule, model & transitive licenses) |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) & [`SUPPORT.md`](SUPPORT.md) | DCO sign-off, Conventional Commits, local test commands, and support channels |

---

## Running the Documentation Portal Locally

```bash
cd docs
npm ci
npm run dev   # http://localhost:3001
```
