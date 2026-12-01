# Chatty Operations Runbook

This runbook documents the supported production architecture and release procedures for **Chatty by PersonaliAI**. Chatty keeps its application containers portable across Docker Compose, Google Cloud Run, Kubernetes (`deploy/helm/chatty/`), Render, and Railway while Supabase remains the managed system of record for Auth, PostgreSQL (`pgvector`), Storage, and Realtime.

---

## Environments

| Environment | Frontend | API & Workers | Data Tier | Deployment Owner |
|---|---|---|---|---|
| Local | Next.js 16 dev server | FastAPI / Uvicorn + optional `--profile automation` | Managed Supabase project | Developer |
| Hosted (Chatty Cloud) | Firebase App Hosting | Google Cloud Run (`chatty-api`, `chatty-voice-worker`) | Managed Supabase (PostgreSQL + RLS) | PersonaliAI |
| Enterprise Self-Hosted | Docker Compose / Kubernetes Helm Chart | Docker Compose / Kubernetes (`deploy/helm/chatty/`) | Managed Supabase + optional Redis | Customer Operator |

Never place production secrets in `.env.example`, `env.yaml.example`, Docker images, browser bundles, or Git history. Store credentials in Google Secret Manager, HashiCorp Vault, AWS Secrets Manager, or Kubernetes External Secrets.

---

## Operational Endpoints & Probes

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /health` & `GET /health/live` | Public | Lightweight container liveness probe (always HTTP 200 while HTTP server accepts requests). Use for Docker `HEALTHCHECK` and Kubernetes `livenessProbe`. |
| `GET /ready`, `GET /readyz`, `GET /health/ready` | Public | Dependency-aware readiness probe verifying Supabase configuration, DB connectivity, and circuit breakers (HTTP 200 `ready` / HTTP 503 `not_ready`). Use for load balancers, Render, and Kubernetes `readinessProbe`. |
| `GET /health/deep` | `X-Function-Secret` header | Full diagnostic snapshot (database latency, Redis cache status, circuit breakers, uptime). |
| `GET /metrics` | Optional `Authorization: Bearer <METRICS_TOKEN>` or `X-Function-Secret` | Prometheus text exposition format for scraping via Kubernetes `ServiceMonitor` or Grafana Agent. |

---

## Local Verification & Pre-Release Gate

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

To test the opt-in durable automation stack locally with authenticated Redis:

```bash
# In repository root (ensure REDIS_PASSWORD is set in root .env or shell)
REDIS_PASSWORD="change-me-local-redis" docker compose --profile automation up -d \
  automation-redis automation-worker campaign-scheduler event-log-worker
```

A release must not be promoted when SQL migrations are pending, tests or security scans fail, or Gitleaks detects unredacted credentials.

---

## Cloud Run Release Checklist (`chatty-api`)

The production Cloud Run service is `chatty-api` in region `us-central1` (see [`backend/DEPLOY_CLOUD_RUN.md`](../DEPLOY_CLOUD_RUN.md) for full Secret Manager bootstrap steps).

1. **Capture rollback state & verify tests**:
   ```bash
   PROJECT_ID=$(gcloud config get-value project)
   REGION=us-central1
   SHORT_SHA=$(git rev-parse --short HEAD)
   API_PREVIOUS=$(gcloud run services describe chatty-api --project "$PROJECT_ID" --region "$REGION" --format="value(status.latestReadyRevisionName)")
   ```
2. **Apply additive database migrations** before routing new traffic:
   ```bash
   cd backend
   python scripts/apply_migrations.py "postgresql://postgres:DB_PASSWORD@DB_HOST:5432/postgres"
   ```
3. **Build immutable `$SHORT_SHA` image** via Cloud Build:
   ```bash
   gcloud builds submit --config cloudbuild-api.yaml --substitutions="SHORT_SHA=${SHORT_SHA}" .
   ```
4. **Deploy with Google Secret Manager (`--set-secrets`)**:
   ```bash
   IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/cloud-run-source-deploy/chatty-api:${SHORT_SHA}"
   gcloud run deploy chatty-api \
     --image "${IMAGE}" \
     --region "${REGION}" \
     --project "${PROJECT_ID}" \
     --env-vars-file env.yaml \
     --set-secrets="SUPABASE_SECRET_KEY=SUPABASE_SECRET_KEY:latest,SUPABASE_DB_PASSWORD=SUPABASE_DB_PASSWORD:latest,FUNCTION_SECRET=FUNCTION_SECRET:latest,BYOK_ENCRYPTION_KEY=BYOK_ENCRYPTION_KEY:latest,GEMINI_API_KEY=GEMINI_API_KEY:latest,POLAR_ACCESS_TOKEN=POLAR_ACCESS_TOKEN:latest,POLAR_WEBHOOK_SECRET=POLAR_WEBHOOK_SECRET:latest,RESEND_API_KEY=RESEND_API_KEY:latest" \
     --min-instances 1 \
     --max-instances 10 \
     --memory 2Gi \
     --cpu 2 \
     --timeout 300 \
     --quiet
   ```
5. **Verify probes and traffic split**:
   ```bash
   curl -fsS "https://api.chatty.personaliai.com/health"
   curl -fsS "https://api.chatty.personaliai.com/readyz"
   gcloud run services describe chatty-api --project "$PROJECT_ID" --region "$REGION" --format="value(status.latestReadyRevisionName,status.traffic)"
   ```

### Rollback

Traffic rollback does not delete failed revisions or mutate data:

```bash
gcloud run services update-traffic chatty-api \
  --to-revisions "${API_PREVIOUS}=100" \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --quiet
```

Re-verify `/health` and `/readyz` immediately after rollback. Never roll back a PostgreSQL migration by traffic shift alone; apply a reviewed additive forward migration or restore from verified backups.

---

## Kubernetes Deployment (Helm Chart)

Enterprise Kubernetes clusters can deploy the full stack via [`deploy/helm/chatty/`](../../deploy/helm/chatty/):

```bash
helm lint deploy/helm/chatty
helm upgrade --install chatty deploy/helm/chatty \
  --namespace chatty --create-namespace \
  --set secrets.existingSecret=chatty-prod-secrets \
  --set ingress.enabled=true \
  --set ingress.frontendHost=chatty.example.com \
  --set ingress.apiHost=api.chatty.example.com \
  --set serviceMonitor.enabled=true
```

---

## Zero-Downtime Encryption Key Rotation (`BYOK_ENCRYPTION_KEY`)

`app/core/crypto.py` encrypts all newly saved secrets with authenticated **AES-256-GCM** (`v2:` envelope) and transparently decrypts legacy **Fernet** (`gAAAA`) envelopes:

1. Generate a new 256-bit key: `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
2. Append the current `BYOK_ENCRYPTION_KEY` to `BYOK_ENCRYPTION_PREVIOUS_KEYS` (comma-separated) in Secret Manager.
3. Set `BYOK_ENCRYPTION_KEY` to the new key and roll out a new revision.
4. All newly saved secrets immediately encrypt with the new key while existing rows decrypt cleanly using `BYOK_ENCRYPTION_PREVIOUS_KEYS`.
5. Once all stored rows have been re-encrypted, remove the retired key from `BYOK_ENCRYPTION_PREVIOUS_KEYS`.

---

## Durable Redis Streams Workers

The default job stream is `chatty:jobs`; webhook and async automation jobs use `chatty:webhooks` when `CHATTY_JOB_QUEUE_URL` is configured:

```bash
CHATTY_JOB_QUEUE_URL="redis://:${REDIS_PASSWORD}@redis:6379/0" python -m app.workers.webhook_worker
CHATTY_JOB_QUEUE_URL="redis://:${REDIS_PASSWORD}@redis:6379/0" python -m app.workers.campaign_scheduler
python -m app.workers.event_log_worker
```

- **Handled Job Types**: `webhook.deliver`, `woocommerce.sync`, `webhook.fanout`, `email.ticket_reply`, `email.ticket_escalation`, `widget.ticket_escalation`, `widget.unanswered`, `whatsapp.message`, `documents.index_folder`, `documents.index_file`, `crawl.pages`, `crawl.scheduled`, and `campaign.dispatch`.
- **Worker Tuning Variables**: `CHATTY_WORKER_GROUP`, `CHATTY_WORKER_MAX_ATTEMPTS`, `CHATTY_WORKER_PENDING_IDLE_MS`, `CHATTY_WORKER_RECOVER_COUNT`, `CHATTY_WORKER_RETRY_BACKOFF_BASE_SECONDS`, `CHATTY_WORKER_RETRY_BACKOFF_CAP_SECONDS`, `CHATTY_WORKER_CONCURRENCY_LOCK_TTL_SECONDS`, `CHATTY_WORKER_CONCURRENCY_LOCK_WAIT_SECONDS`, `CHATTY_WORKER_CONCURRENCY_BUSY_RETRY_DELAY_SECONDS`, `CHATTY_WORKER_IDEMPOTENCY_LOCK_TTL_SECONDS`.
- **Fail-Closed Safety**: Production sync requests fail closed when `CHATTY_JOB_QUEUE_URL` is missing (use `CHATTY_ALLOW_EPHEMERAL_JOBS=true` for local dev only). Keep `campaign_scheduler` at 1 active replica (or rely on its 24-hour Redis claim lease) and scale `webhook_worker` horizontally.
- **Dead-Letter Replay**: Inspect and replay a single dead-letter entry safely:
  ```bash
  CHATTY_JOB_QUEUE_URL="redis://:${REDIS_PASSWORD}@redis:6379/0" \
    python scripts/replay_dead_letter.py 1712345678901-0
  ```

---

## Firebase App Hosting Rollout Trigger

Firebase App Hosting deploys only `frontend/`. Configure **Required paths** to `frontend/**` under **App Hosting → `chatty` backend → Settings → Rollouts** so backend-only or docs-only commits do not trigger redundant frontend builds. Keep Firebase connected directly to `PersonaliAI/chatty` (`main`).

---

## Incident Response & Release Evidence

- **Credential Exposure**: Revoke/rotate the exposed credential first (using `BYOK_ENCRYPTION_PREVIOUS_KEYS` if rotating encryption keys), scrub Git history if needed, verify Gitleaks passes, and redeploy.
- **Bad Application Revision**: Roll back Cloud Run traffic or Helm release immediately, preserve logs and `X-Request-ID` traces before mutating data.
- **Release Evidence**: Automated releases (`.github/workflows/release.yml`) attach commit SHA, multi-arch GHCR image digests, CycloneDX SBOMs, SLSA build provenance attestations, and `SHA256SUMS.txt` directly to GitHub Releases.
