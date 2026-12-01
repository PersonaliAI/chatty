# Chatty Product & Engineering Roadmap

This roadmap outlines our planned enterprise and open-source priorities. Dates represent target quarters rather than contractual commitments; community input via [GitHub Discussions](https://github.com/PersonaliAI/chatty/discussions) helps shape prioritization.

---

## Shipped — Q4 2026 (v2.3.x Enterprise Foundation)

- [x] **Authenticated AES-256-GCM Secret Storage** (`v2:` envelope) with transparent legacy Fernet decryption and zero-downtime key rotation (`BYOK_ENCRYPTION_PREVIOUS_KEYS`)
- [x] **81-Tool FastMCP Server** with OAuth 2.0 PKCE (`chat`, `read`, `write`, `admin` scopes) & API key authentication
- [x] **7-Channel Omnichannel Hub** (WhatsApp, Messenger, Instagram, TikTok, Telegram, Twilio SMS, Inbound Email) + Slack escalations
- [x] **LiveKit WebRTC Voice Studio** with 5 visualizers, modular pipeline & realtime modes, and mobile SDK parity
- [x] **Kubernetes Helm Chart** (`deploy/helm/chatty/`) with HPA, PDB, NetworkPolicy, and Prometheus `ServiceMonitor`
- [x] **Supply Chain Security**: multi-arch GHCR releases, CycloneDX SBOMs, SLSA build provenance attestation, pinned Gitleaks, Trivy, Hadolint, Bandit, and blocking `pip-audit`/`npm audit`
- [x] **Polar.sh Billing & Standard Webhooks** (`webhook-id`, `webhook-timestamp`, `webhook-signature`)

---

## Near-Term — Q1 2027 (v2.4.x Enterprise Identity & Observability)

- [ ] **Enterprise SSO (SAML 2.0 & OIDC)**: IdP-initiated login, SCIM user/group provisioning, and organization-level RBAC enforcement
- [ ] **OpenTelemetry (OTEL) Distributed Tracing**: end-to-end trace propagation across FastAPI, Redis Streams workers, RAG retrieval, and LLM tool loops
- [ ] **SOC 2 Type II Readiness Controls**: automated evidence collection exports, immutable SIEM log streaming (Datadog, Splunk, S3), and key-rotation reminders
- [ ] **Shopify & Stripe Commerce Adapters**: native Shopify Admin GraphQL catalog sync and checkout status alongside WooCommerce
- [ ] **Multi-Region Data Residency**: documented EU-only Supabase + Cloud Run / Kubernetes deployment blueprint

---

## Mid-Term — Q2 2027 (v2.5.x Scale & Autonomous Workflows)

- [ ] **Pluggable External Vector Backends**: optional adapter interface for Qdrant / pgvector read-replicas at 10M+ chunk scale
- [ ] **Voice Agent SIP / PSTN Trunking**: direct phone-number inbound/outbound calling via LiveKit SIP with warm transfer to human agents
- [ ] **Eval & Regression Harness**: automated RAG faithfulness, citation accuracy, and hallucination benchmarking in CI and dashboard
- [ ] **Community Plugin & Channel SDK**: standardized adapter specification and generator for community-contributed channels (Discord, Microsoft Teams, Line, Zalo)
- [ ] **Helm Chart OCI Registry & Official Terraform Modules**: published `oci://ghcr.io/personaliai/charts/chatty` and AWS/GCP/Azure reference Terraform modules

---

## How to Influence the Roadmap

- **Vote or propose features**: Open a [Feature Request](https://github.com/PersonaliAI/chatty/issues/new?template=feature_request.md) or join [GitHub Discussions](https://github.com/PersonaliAI/chatty/discussions).
- **Sponsor or contribute**: Review [CONTRIBUTING.md](CONTRIBUTING.md) and [GOVERNANCE.md](GOVERNANCE.md).
