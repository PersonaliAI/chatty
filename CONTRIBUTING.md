# Contributing to Chatty

Thank you for contributing to **Chatty by PersonaliAI**! This guide covers our development workflow, commit and sign-off standards, and local verification commands so your pull request merges smoothly.

---

## 1. Before You Start

- For substantial features, new dependencies, or architectural changes, open a [GitHub Issue](https://github.com/PersonaliAI/chatty/issues) or [Discussion](https://github.com/PersonaliAI/chatty/discussions) first so maintainers can align on design before you invest time.
- For security vulnerabilities, **never** open a public issue or PR — follow [SECURITY.md](SECURITY.md).
- All participation is governed by our [Code of Conduct](CODE_OF_CONDUCT.md) and [Governance Policy](GOVERNANCE.md).

---

## 2. Local Development Setup

### Prerequisites
- Python 3.11+
- Node.js 22+ and npm
- Docker 24+ (for Compose smoke verification)
- Optional: `pre-commit` (`pip install pre-commit && pre-commit install`)

### Quick Bootstrap

```bash
git clone --recurse-submodules https://github.com/PersonaliAI/chatty.git
cd chatty
make setup
```

Or manually:

```bash
# Backend
cd backend
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt pytest ruff mypy bandit pip-audit

# Frontend
cd ../frontend
npm ci

# React SDK
cd packages/chatty-react
npm ci
```

---

## 3. Commit Standards & Developer Certificate of Origin (DCO)

### Conventional Commits
All pull request titles and commits should follow [Conventional Commits 1.0.0](https://www.conventionalcommits.org/):

- `feat(api): add Webhook replay filter by status`
- `fix(security): enforce SSRF DNS pinning on redirect targets`
- `docs(guides): update MCP OAuth scope reference`
- `ci(release): add CycloneDX SBOM attestation step`
- `chore(deps): bump livekit-agents to 1.8.5`

### Developer Certificate of Origin (DCO 1.1)
Every commit **must** include a `Signed-off-by:` trailer certifying that you have the right to submit the contribution under the repository's [MIT License](LICENSE):

```bash
git commit -s -m "feat(flows): support regex validation on question nodes"
```

This appends:

```text
Signed-off-by: Your Real Name <your.email@example.com>
```

By signing off, you agree to the [Developer Certificate of Origin 1.1](https://developercertificate.org/).

---

## 4. Required Verification Commands

Run the relevant checks locally before opening a pull request (or run `make test lint typecheck`):

### Backend (Python)
```bash
cd backend
python -m compileall -q main.py app plugins voice_agent_cli
ruff check main.py app plugins voice_agent_cli
mypy --config-file pyproject.toml
bandit -c pyproject.toml -r main.py app plugins
BYOK_ENCRYPTION_KEY="kLaaohqu72wbf-6sqsj4_yNq2MYBEREBnQ42qEtwRIk=" \
  python -m pytest tests/ voice_agent_cli/tests/ -q
pip-audit -r requirements.txt
```

### Frontend (Next.js 16)
```bash
cd frontend
npx tsc --noEmit
npm run lint
npm run test:all
npm run test:design-snapshot
npm run test:contrast
npm audit --audit-level=high
```

### React SDK (`@personaliai/react-widget`)
```bash
cd frontend/packages/chatty-react
npm run build
npm test
```

### Docker, Helm & Docs (when touched)
```bash
docker compose config --quiet
helm lint deploy/helm/chatty
cd docs && npx tsc --noEmit && npm run build
```

---

## 5. Pull Request Guidelines

- Keep PRs focused — one logical change per PR.
- Include unit or regression tests for bug fixes and new functionality.
- Never commit `.env`, `.env.local`, `env.yaml`, API keys, tokens, or customer data (enforced by Gitleaks in pre-commit and CI).
- Update documentation (`README.md`, `docs/`, `CLAIMS_REGISTER.md`, or `CHANGELOG.md`) whenever public behavior, MCP tools, or deployment configs change.
- Review [`.github/CODEOWNERS`](.github/CODEOWNERS) to see which maintainer team will review your change.

---

## 6. Good First Areas

- **Omnichannel & Commerce Adapters**: Discord, Microsoft Teams, Shopify, or regional messaging channels.
- **Voice Agent Providers**: Additional STT/TTS or LiveKit realtime provider adapters with unit tests.
- **Observability & IaC**: OpenTelemetry spans, Grafana dashboards, Terraform examples, and Helm improvements.
- **Tests & Docs**: Expanding `backend/tests/`, `backend/voice_agent_cli/tests/`, and deployment recipes in `docs/`.
