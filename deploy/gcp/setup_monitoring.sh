#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# Antigravity-bot Free-Tier GCP System Health Monitoring Setup
# =============================================================================
# Creates:
#   1. Log-based metrics: antigravity_kill_switch_trips & antigravity_cycle_errors
#   2. Cloud Monitoring Dashboard: "Antigravity Bot — System Health & Risk Monitor"
#   3. Alert Policies: Cloud Run Job failure + Kill Switch CRITICAL alert
#   4. Optional Email Notification Channel if ALERT_EMAIL is set
#
# Cost: $0/month (within GCP Always Free tier for a 4h bot)
# =============================================================================

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}"
ALERT_EMAIL="${ALERT_EMAIL:-}"
JOB_NAME="${JOB_NAME:-antigravity-bot}"

if [[ -z "${PROJECT_ID}" || "${PROJECT_ID}" == "(unset)" ]]; then
  echo "ERROR: PROJECT_ID is not set." >&2
  exit 1
fi

echo "==> Setting up free-tier Cloud Monitoring on project=${PROJECT_ID}..."
gcloud config set project "${PROJECT_ID}" >/dev/null
gcloud services enable monitoring.googleapis.com logging.googleapis.com

echo "==> 1/4 Creating log-based metrics..."
if ! gcloud logging metrics describe antigravity_kill_switch_trips >/dev/null 2>&1; then
  gcloud logging metrics create antigravity_kill_switch_trips \
    --description="Counts CRITICAL equity-floor kill switch triggers in Antigravity-bot" \
    --log-filter="resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"${JOB_NAME}\" AND (severity>=CRITICAL OR textPayload:\"Equity floor breached\" OR jsonPayload.message:\"Equity floor breached\")"
fi

if ! gcloud logging metrics describe antigravity_cycle_errors >/dev/null 2>&1; then
  gcloud logging metrics create antigravity_cycle_errors \
    --description="Counts ERROR/CRITICAL logs in Antigravity-bot Cloud Run Job" \
    --log-filter="resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"${JOB_NAME}\" AND severity>=ERROR"
fi

CHANNEL_FLAG=""
if [[ -n "${ALERT_EMAIL}" ]]; then
  echo "==> 2/4 Creating email notification channel (${ALERT_EMAIL})..."
  CHANNEL_NAME="$(gcloud monitoring channels create \
    --display-name="Antigravity Bot Alerts (${ALERT_EMAIL})" \
    --type=email \
    --channel-labels="email_address=${ALERT_EMAIL}" \
    --format='value(name)')"
  echo "    Created channel: ${CHANNEL_NAME}"
  CHANNEL_FLAG="--notification-channels=${CHANNEL_NAME}"
else
  echo "==> 2/4 Skipping email channel (set ALERT_EMAIL=you@example.com to enable email alerts)."
fi

echo "==> 3/4 Creating Cloud Monitoring System Health Dashboard..."
EXISTING_DASH="$(gcloud monitoring dashboards list \
  --filter='displayName="Antigravity Bot — System Health & Risk Monitor"' \
  --format='value(name)' | head -n 1 || true)"
if [[ -z "${EXISTING_DASH}" ]]; then
  gcloud monitoring dashboards create --config-from-file=deploy/gcp/monitoring-dashboard.json
else
  echo "    Dashboard already exists: ${EXISTING_DASH}"
fi

echo "==> 4/4 Creating Alert Policies (Job Failure + Kill Switch)..."
EXISTING_JOB_ALERT="$(gcloud monitoring policies list \
  --filter='displayName="Antigravity Bot — Cloud Run Job Failure"' \
  --format='value(name)' | head -n 1 || true)"

if [[ -z "${EXISTING_JOB_ALERT}" ]]; then
  cat >/tmp/ag_alert_job_fail.json <<EOF
{
  "displayName": "Antigravity Bot — Cloud Run Job Failure",
  "combiner": "OR",
  "enabled": true,
  "conditions": [
    {
      "displayName": "Cloud Run Job failed execution",
      "conditionThreshold": {
        "filter": "resource.type = \"cloud_run_job\" AND resource.labels.job_name = \"${JOB_NAME}\" AND metric.type = \"run.googleapis.com/job/completed_execution_count\" AND metric.labels.result = \"failed\"",
        "aggregations": [
          {
            "alignmentPeriod": "300s",
            "perSeriesAligner": "ALIGN_SUM"
          }
        ],
        "comparison": "COMPARISON_GT",
        "thresholdValue": 0,
        "duration": "0s",
        "trigger": { "count": 1 }
      }
    }
  ],
  "documentation": {
    "content": "Antigravity-bot Cloud Run Job (${JOB_NAME}) reported a failed execution. Inspect Cloud Logging for stack traces or RPC/API errors.",
    "mimeType": "text/markdown"
  }
}
EOF
  gcloud monitoring policies create --policy-from-file=/tmp/ag_alert_job_fail.json ${CHANNEL_FLAG}
  rm -f /tmp/ag_alert_job_fail.json
else
  echo "    Job failure alert policy already exists."
fi

EXISTING_KS_ALERT="$(gcloud monitoring policies list \
  --filter='displayName="Antigravity Bot — Kill Switch Triggered"' \
  --format='value(name)' | head -n 1 || true)"

if [[ -z "${EXISTING_KS_ALERT}" ]]; then
  cat >/tmp/ag_alert_kill_switch.json <<EOF
{
  "displayName": "Antigravity Bot — Kill Switch Triggered",
  "combiner": "OR",
  "enabled": true,
  "conditions": [
    {
      "displayName": "Equity floor kill switch triggered",
      "conditionMatchedLog": {
        "filter": "resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"${JOB_NAME}\" AND (severity>=CRITICAL OR jsonPayload.message:\"Equity floor breached\")"
      }
    }
  ],
  "alertStrategy": {
    "notificationRateLimit": { "period": "300s" }
  },
  "documentation": {
    "content": "CRITICAL: Antigravity-bot breached the equity floor kill switch and halted new buys. Inspect wallet balances and logs before resetting.",
    "mimeType": "text/markdown"
  }
}
EOF
  gcloud monitoring policies create --policy-from-file=/tmp/ag_alert_kill_switch.json ${CHANNEL_FLAG}
  rm -f /tmp/ag_alert_kill_switch.json
else
  echo "    Kill switch alert policy already exists."
fi

echo "==> Cloud Monitoring setup complete!"
echo "    Dashboard: https://console.cloud.google.com/monitoring/dashboards?project=${PROJECT_ID}"
echo "    Alerts:    https://console.cloud.google.com/monitoring/alerting?project=${PROJECT_ID}"
