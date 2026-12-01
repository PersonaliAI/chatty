# Chatty Backend API — Google Cloud Run Deployment Guide

This guide details how to deploy the Chatty FastAPI backend (`chatty-api`) and LiveKit voice worker (`chatty-voice-worker`) to Google Cloud Run using immutable container builds and Google Secret Manager.

---

## 1. Prerequisites

1. Install and authenticate the Google Cloud SDK (`gcloud`):
   ```bash
   gcloud auth login
   gcloud config set project YOUR_GCP_PROJECT_ID
   ```
2. Enable the required APIs:
   ```bash
   gcloud services enable \
     run.googleapis.com \
     artifactregistry.googleapis.com \
     cloudbuild.googleapis.com \
     secretmanager.googleapis.com
   ```
3. Store all sensitive credentials in **Google Secret Manager** (never commit plaintext secrets to `env.yaml` or container images):
   ```bash
   for SECRET_NAME in \
     SUPABASE_SECRET_KEY \
     SUPABASE_DB_PASSWORD \
     FUNCTION_SECRET \
     BYOK_ENCRYPTION_KEY \
     GEMINI_API_KEY \
     POLAR_ACCESS_TOKEN \
     POLAR_WEBHOOK_SECRET \
     RESEND_API_KEY \
     LIVEKIT_API_KEY \
     LIVEKIT_API_SECRET; do
     gcloud secrets create "$SECRET_NAME" --replication-policy="automatic" || true
   done
   ```
   Grant your Cloud Run runtime service account the `roles/secretmanager.secretAccessor` IAM role.
4. Prepare non-secret runtime configuration in `backend/env.yaml` (gitignored):
   ```bash
   cd backend
   cp env.yaml.example env.yaml
   # Fill in non-secret values only (SUPABASE_URL, CHATTY_BACKEND_URL, CHATTY_FRONTEND_URL, ALLOWED_ORIGINS, etc.)
   ```

---

## 2. Build Immutable Container Image (Cloud Build)

Build and tag with the commit `$SHORT_SHA` using `cloudbuild-api.yaml`:

```bash
cd backend
SHORT_SHA=$(git rev-parse --short HEAD)
gcloud builds submit \
  --config cloudbuild-api.yaml \
  --substitutions="SHORT_SHA=${SHORT_SHA}" \
  .
```

---

## 3. Deploy `chatty-api` to Cloud Run

Deploy the immutable `$SHORT_SHA` image with `--set-secrets` referencing Secret Manager:

```bash
REGION=us-central1
PROJECT_ID=$(gcloud config get-value project)
SHORT_SHA=$(git rev-parse --short HEAD)
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/cloud-run-source-deploy/chatty-api:${SHORT_SHA}"

gcloud run deploy chatty-api \
  --image "${IMAGE}" \
  --region "${REGION}" \
  --project "${PROJECT_ID}" \
  --env-vars-file env.yaml \
  --set-secrets="SUPABASE_SECRET_KEY=SUPABASE_SECRET_KEY:latest,SUPABASE_DB_PASSWORD=SUPABASE_DB_PASSWORD:latest,FUNCTION_SECRET=FUNCTION_SECRET:latest,BYOK_ENCRYPTION_KEY=BYOK_ENCRYPTION_KEY:latest,GEMINI_API_KEY=GEMINI_API_KEY:latest,POLAR_ACCESS_TOKEN=POLAR_ACCESS_TOKEN:latest,POLAR_WEBHOOK_SECRET=POLAR_WEBHOOK_SECRET:latest,RESEND_API_KEY=RESEND_API_KEY:latest" \
  --allow-unauthenticated \
  --min-instances 1 \
  --max-instances 10 \
  --memory 2Gi \
  --cpu 2 \
  --timeout 300
```

Verify liveness and readiness probes before routing traffic:

```bash
SERVICE_URL=$(gcloud run services describe chatty-api --region "${REGION}" --format="value(status.url)")
curl -fsS "${SERVICE_URL}/health"
curl -fsS "${SERVICE_URL}/readyz"
```

---

## 4. Deploy `chatty-voice-worker` (Optional LiveKit Voice Agent)

```bash
cd backend
SHORT_SHA=$(git rev-parse --short HEAD)
gcloud builds submit \
  --config cloudbuild-voice-worker.yaml \
  --substitutions="SHORT_SHA=${SHORT_SHA}" \
  .

gcloud run deploy chatty-voice-worker \
  --image "${REGION}-docker.pkg.dev/${PROJECT_ID}/cloud-run-source-deploy/chatty-voice-worker:${SHORT_SHA}" \
  --region "${REGION}" \
  --project "${PROJECT_ID}" \
  --env-vars-file env.yaml \
  --set-secrets="SUPABASE_SECRET_KEY=SUPABASE_SECRET_KEY:latest,BYOK_ENCRYPTION_KEY=BYOK_ENCRYPTION_KEY:latest,LIVEKIT_API_KEY=LIVEKIT_API_KEY:latest,LIVEKIT_API_SECRET=LIVEKIT_API_SECRET:latest" \
  --no-cpu-throttling \
  --min-instances 1 \
  --max-instances 5 \
  --memory 2Gi \
  --cpu 2
```

---

## 5. Custom Domain & Rollback

Map your custom backend domain (e.g. `api.chatty.example.com`) to `chatty-api`:

```bash
gcloud beta run domain-mappings create \
  --service chatty-api \
  --domain api.chatty.example.com \
  --region us-central1 \
  --project "${PROJECT_ID}"
```

To roll back to a previous healthy revision:

```bash
gcloud run services update-traffic chatty-api \
  --to-revisions PREVIOUS_REVISION_NAME=100 \
  --region us-central1 \
  --project "${PROJECT_ID}"
```
