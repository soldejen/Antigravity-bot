#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# Antigravity-bot GCP Cloud Run Job + Scale-to-Zero Web Dashboard + Scheduler
# =============================================================================
# Usage:
#   PROJECT_ID=my-gcp-project REGION=us-central1 ./deploy/gcp/deploy.sh
#
# Cost: ~$0.00/month (within GCP Always Free tier)
# Safety:
#   - Defaults to DRY_RUN=true.
#   - Dashboard service is strictly read-only, scales to 0, holds NO private key,
#     and is protected by DASHBOARD_TOKEN.
# =============================================================================

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${REGION:-us-central1}"
AR_REPO="${AR_REPO:-antigravity-bot}"
IMAGE_NAME="${IMAGE_NAME:-antigravity-bot}"
JOB_NAME="${JOB_NAME:-antigravity-bot}"
DASHBOARD_SERVICE="${DASHBOARD_SERVICE:-antigravity-dashboard}"
SCHEDULER_NAME="${SCHEDULER_NAME:-antigravity-bot-4h}"
SA_NAME="${SA_NAME:-antigravity-bot-sa}"
STATE_BUCKET="${STATE_BUCKET:-${PROJECT_ID}-antigravity-bot-state}"
DRY_RUN="${DRY_RUN:-true}"
STRATEGY_PROFILE="${STRATEGY_PROFILE:-aggressive}"
BAR_INTERVAL="${BAR_INTERVAL:-1h}"
CYCLE_INTERVAL_SECONDS="${CYCLE_INTERVAL_SECONDS:-900}"
SCHEDULER_CRON="${SCHEDULER_CRON:-2,17,32,47 * * * *}"
ENABLED_SYMBOLS="${ENABLED_SYMBOLS:-SOL,JUP,RAY,BONK,WIF,TROLL}"
USE_MACRO_TREND_FILTER="${USE_MACRO_TREND_FILTER:-true}"
DEPLOY_DASHBOARD="${DEPLOY_DASHBOARD:-true}"
DASHBOARD_TOKEN="${DASHBOARD_TOKEN:-}"
RUN_IMMEDIATE_TEST="${RUN_IMMEDIATE_TEST:-true}"

if [[ -z "${PROJECT_ID}" || "${PROJECT_ID}" == "(unset)" ]]; then
  echo "ERROR: PROJECT_ID is not set. Run: PROJECT_ID=<your-gcp-project> $0" >&2
  exit 1
fi

SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${IMAGE_NAME}:latest"

echo "==> Deploying ${JOB_NAME} to project=${PROJECT_ID}, region=${REGION}, DRY_RUN=${DRY_RUN}, PROFILE=${STRATEGY_PROFILE}, BAR=${BAR_INTERVAL}"
gcloud config set project "${PROJECT_ID}" >/dev/null

echo "==> 1/8 Enabling required Google Cloud APIs..."
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  cloudscheduler.googleapis.com \
  storage.googleapis.com \
  secretmanager.googleapis.com \
  monitoring.googleapis.com \
  logging.googleapis.com \
  iam.googleapis.com

echo "==> 2/8 Creating Artifact Registry repository (${AR_REPO}) if needed..."
if ! gcloud artifacts repositories describe "${AR_REPO}" --location="${REGION}" >/dev/null 2>&1; then
  gcloud artifacts repositories create "${AR_REPO}" \
    --repository-format=docker \
    --location="${REGION}" \
    --description="Antigravity-bot container images"
fi

echo "==> 3/8 Creating GCS state bucket (gs://${STATE_BUCKET}) if needed..."
if ! gcloud storage buckets describe "gs://${STATE_BUCKET}" >/dev/null 2>&1; then
  gcloud storage buckets create "gs://${STATE_BUCKET}" \
    --location="${REGION}" \
    --uniform-bucket-level-access
fi

echo "==> 4/8 Creating runtime service account (${SA_EMAIL}) and IAM bindings..."
if ! gcloud iam service-accounts describe "${SA_EMAIL}" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${SA_NAME}" \
    --display-name="Antigravity Spot Bot Runtime SA"
fi

gcloud storage buckets add-iam-policy-binding "gs://${STATE_BUCKET}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/storage.objectAdmin" >/dev/null

gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/run.invoker" >/dev/null

echo "==> 5/8 Building and pushing container image via Cloud Build..."
gcloud builds submit \
  --config=deploy/gcp/cloudbuild.yaml \
  --substitutions="_REGION=${REGION},_AR_REPO=${AR_REPO},_IMAGE_NAME=${IMAGE_NAME},_TAG=latest" \
  .

echo "==> 6/8 Deploying Cloud Run Job (${JOB_NAME})..."
# Use ^@^ delimiter so ENABLED_SYMBOLS commas are passed cleanly
JOB_ENV="^@^DRY_RUN=${DRY_RUN}@LOG_FORMAT=json@STRATEGY_PROFILE=${STRATEGY_PROFILE}@BAR_INTERVAL=${BAR_INTERVAL}@CYCLE_INTERVAL_SECONDS=${CYCLE_INTERVAL_SECONDS}@ENABLED_SYMBOLS=${ENABLED_SYMBOLS}@USE_MACRO_TREND_FILTER=${USE_MACRO_TREND_FILTER}@INITIAL_CAPITAL_USD=50.0@EQUITY_FLOOR_USD=40.0@GAS_RESERVE_SOL=0.05@MAX_POSITIONS=1@GCS_STATE_BUCKET=${STATE_BUCKET}@GCS_STATE_OBJECT=state/bot_state.db"

if gcloud run jobs describe "${JOB_NAME}" --region="${REGION}" >/dev/null 2>&1; then
  gcloud run jobs update "${JOB_NAME}" \
    --region="${REGION}" \
    --image="${IMAGE_URI}" \
    --service-account="${SA_EMAIL}" \
    --tasks=1 \
    --max-retries=1 \
    --task-timeout=300s \
    --cpu=1 \
    --memory=512Mi \
    --set-env-vars="${JOB_ENV}"
else
  gcloud run jobs create "${JOB_NAME}" \
    --region="${REGION}" \
    --image="${IMAGE_URI}" \
    --service-account="${SA_EMAIL}" \
    --tasks=1 \
    --max-retries=1 \
    --task-timeout=300s \
    --cpu=1 \
    --memory=512Mi \
    --set-env-vars="${JOB_ENV}"
fi

echo "==> 7/8 Configuring Cloud Scheduler (${SCHEDULER_NAME} at '${SCHEDULER_CRON}' UTC)..."
JOB_URI="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT_ID}/jobs/${JOB_NAME}:run"
if gcloud scheduler jobs describe "${SCHEDULER_NAME}" --location="${REGION}" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "${SCHEDULER_NAME}" \
    --location="${REGION}" \
    --schedule="${SCHEDULER_CRON}" \
    --time-zone="UTC" \
    --uri="${JOB_URI}" \
    --http-method=POST \
    --oauth-service-account-email="${SA_EMAIL}"
else
  gcloud scheduler jobs create http "${SCHEDULER_NAME}" \
    --location="${REGION}" \
    --schedule="${SCHEDULER_CRON}" \
    --time-zone="UTC" \
    --uri="${JOB_URI}" \
    --http-method=POST \
    --oauth-service-account-email="${SA_EMAIL}"
fi

if [[ "${DEPLOY_DASHBOARD}" == "true" ]]; then
  echo "==> 8/8 Deploying scale-to-zero read-only Monitoring Dashboard (${DASHBOARD_SERVICE})..."
  if [[ -z "${DASHBOARD_TOKEN}" ]]; then
    DASHBOARD_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  fi
  DASH_ENV="^@^DRY_RUN=${DRY_RUN}@LOG_FORMAT=json@STRATEGY_PROFILE=${STRATEGY_PROFILE}@BAR_INTERVAL=${BAR_INTERVAL}@CYCLE_INTERVAL_SECONDS=${CYCLE_INTERVAL_SECONDS}@ENABLED_SYMBOLS=${ENABLED_SYMBOLS}@INITIAL_CAPITAL_USD=50.0@EQUITY_FLOOR_USD=40.0@GAS_RESERVE_SOL=0.05@GCS_STATE_BUCKET=${STATE_BUCKET}@GCS_STATE_OBJECT=state/bot_state.db@DASHBOARD_TOKEN=${DASHBOARD_TOKEN}"
  gcloud run deploy "${DASHBOARD_SERVICE}" \
    --region="${REGION}" \
    --image="${IMAGE_URI}" \
    --service-account="${SA_EMAIL}" \
    --command="antigravity-bot" \
    --args="dashboard" \
    --port=8080 \
    --min-instances=0 \
    --max-instances=1 \
    --cpu=1 \
    --memory=256Mi \
    --allow-unauthenticated \
    --set-env-vars="${DASH_ENV}"

  DASH_URL="$(gcloud run services describe "${DASHBOARD_SERVICE}" --region="${REGION}" --format='value(status.url)')"
  echo "==> Monitoring Dashboard deployed: ${DASH_URL}/?token=${DASHBOARD_TOKEN}"
fi

if [[ "${RUN_IMMEDIATE_TEST}" == "true" ]]; then
  echo "==> Triggering immediate dry-run execution to verify..."
  gcloud run jobs execute "${JOB_NAME}" --region="${REGION}" --wait
fi

echo "==> Done! Run ./deploy/gcp/setup_monitoring.sh to enable Cloud Monitoring alerts & dashboard."
