.PHONY: help setup dev-backend dev-frontend test test-backend test-voice test-frontend test-sdk \
        lint lint-backend lint-frontend typecheck security migrate docker-build docker-up docker-down \
        helm-lint clean

PYTHON ?= python3
VENV ?= backend/.venv
NPM ?= npm
COMPOSE ?= docker compose

help: ## Show available Chatty developer commands
	@awk 'BEGIN {FS = ":.*##"; printf "\nChatty Enterprise DevEx Targets:\n\n"} /^[a-zA-Z_-]+:.*?##/ { printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2 } END { printf "\n" }' $(MAKEFILE_LIST)

setup: ## Bootstrap local backend venv, frontend deps, and React SDK deps
	$(PYTHON) -m venv $(VENV)
	$(VENV)/bin/pip install --upgrade pip
	$(VENV)/bin/pip install -r backend/requirements.txt pytest ruff mypy bandit pip-audit
	cd frontend && $(NPM) ci
	cd frontend/packages/chatty-react && $(NPM) ci

dev-backend: ## Run FastAPI backend locally with hot reload (port 8000)
	cd backend && uvicorn main:app --reload --host 0.0.0.0 --port 8000

dev-frontend: ## Run Next.js frontend locally (port 3000)
	cd frontend && $(NPM) run dev

test: test-backend test-frontend test-sdk ## Run all backend, voice, frontend, and React SDK tests

test-backend: ## Run backend + voice agent pytest suites
	cd backend && BYOK_ENCRYPTION_KEY=$${BYOK_ENCRYPTION_KEY:-kLaaohqu72wbf-6sqsj4_yNq2MYBEREBnQ42qEtwRIk=} \
		$(PYTHON) -m pytest tests/ voice_agent_cli/tests/ -q

test-voice: ## Run LiveKit voice agent unit tests
	cd backend && $(PYTHON) -m pytest voice_agent_cli/tests/ -q

test-frontend: ## Run frontend unit, security, design-token, and contrast checks
	cd frontend && $(NPM) run test:all && $(NPM) run test:design-snapshot && $(NPM) run test:contrast

test-sdk: ## Build and test @personaliai/react-widget SDK
	cd frontend/packages/chatty-react && $(NPM) run build && $(NPM) test

lint: lint-backend lint-frontend ## Run linters across backend and frontend

lint-backend: ## Run Ruff and Bandit on backend Python sources
	cd backend && ruff check main.py app plugins voice_agent_cli && bandit -c pyproject.toml -r main.py app plugins

lint-frontend: ## Run ESLint on Next.js frontend
	cd frontend && $(NPM) run lint

typecheck: ## Run Mypy (backend) and TypeScript typecheck (frontend)
	cd backend && mypy --config-file pyproject.toml
	cd frontend && npx tsc --noEmit

security: ## Run local dependency audits and Gitleaks secret scan
	cd backend && pip-audit -r requirements.txt
	cd frontend && $(NPM) audit --audit-level=high
	cd frontend/packages/chatty-react && $(NPM) audit --audit-level=high
	gitleaks detect --config=.gitleaks.toml --redact

migrate: ## Apply ordered SQL migrations (requires DATABASE_URL env var)
	@test -n "$(DATABASE_URL)" || (echo "Set DATABASE_URL=postgresql://..." && exit 1)
	cd backend && $(PYTHON) scripts/apply_migrations.py "$(DATABASE_URL)"

docker-build: ## Build production Docker images (API + Frontend)
	$(COMPOSE) build backend frontend

docker-up: ## Start managed-Supabase Compose stack (API + Frontend)
	$(COMPOSE) up --build -d backend frontend

docker-down: ## Stop Compose stack and remove orphan containers
	$(COMPOSE) down --remove-orphans

helm-lint: ## Lint and dry-run render the Kubernetes Helm chart
	helm lint deploy/helm/chatty
	helm template chatty deploy/helm/chatty > /dev/null

clean: ## Remove local build caches and test outputs
	rm -rf backend/.pytest_cache backend/.mypy_cache backend/.ruff_cache \
	       frontend/.next frontend/test-results frontend/playwright-report
