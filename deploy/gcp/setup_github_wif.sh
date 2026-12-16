#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# One-Time Keyless GitHub Actions -> GCP Setup (Workload Identity Federation)
# =============================================================================
# Run this once in Google Cloud Shell (https://console.cloud.google.com):
#   PROJECT_ID=antigracity-bot GITHUB_REPO=soldejen/Antigravity-bot ./deploy/gcp/setup_github_wif.sh
#
# Security:
#   - Creates a strictly least-privilege `github-deployer` Service Account:
#       * roles/artifactregistry.writer  (push Docker images)
#       * roles/run.developer            (update Cloud Run Job & Dashboard image)
#       * roles/iam.serviceAccountUser   (ONLY on antigravity-bot-sa)
#   - ZERO Secret Manager permissions (can NEVER read solana-private-key!).
#   - ZERO static JSON keys — uses short-lived OIDC tokens locked to your GitHub repo.
# =============================================================================

PROJECT_ID="${PROJECT_ID:-antigracity-bot}"
GITHUB_REPO="${GITHUB_REPO:-soldejen/Antigravity-bot}"
POOL_ID="${POOL_ID:-github-actions-pool}"
PROVIDER_ID="${PROVIDER_ID:-github-oidc}"
DEPLOY_SA_NAME="${DEPLOY_SA_NAME:-github-deployer}"
RUNTIME_SA_NAME="${RUNTIME_SA_NAME:-antigravity-bot-sa}"

PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
DEPLOY_SA_EMAIL="${DEPLOY_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
RUNTIME_SA_EMAIL="${RUNTIME_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

echo "==> Configuring keyless GitHub Actions WIF for ${GITHUB_REPO} on ${PROJECT_ID} (${PROJECT_NUMBER})..."
gcloud config set project "${PROJECT_ID}" >/dev/null
gcloud services enable iamcredentials.googleapis.com sts.googleapis.com iam.googleapis.com

echo "==> 1/4 Creating Workload Identity Pool (${POOL_ID}) if needed..."
if ! gcloud iam workload-identity-pools describe "${POOL_ID}" --location="global" >/dev/null 2>&1; then
  gcloud iam workload-identity-pools create "${POOL_ID}" \
    --location="global" \
    --display-name="GitHub Actions Pool"
fi

echo "==> 2/4 Creating GitHub OIDC Provider (${PROVIDER_ID}) locked to ${GITHUB_REPO}..."
if ! gcloud iam workload-identity-pools providers describe "${PROVIDER_ID}" \
  --location="global" \
  --workload-identity-pool="${POOL_ID}" >/dev/null 2>&1; then
  gcloud iam workload-identity-pools providers create-oidc "${PROVIDER_ID}" \
    --location="global" \
    --workload-identity-pool="${POOL_ID}" \
    --display-name="GitHub Actions OIDC" \
    --issuer-uri="https://token.actions.githubusercontent.com" \
    --attribute-mapping="google.subject=assertion.sub,attribute.actor=assertion.actor,attribute.repository=assertion.repository,attribute.ref=assertion.ref" \
    --attribute-condition="assertion.repository == '${GITHUB_REPO}' && assertion.ref == 'refs/heads/main'"
fi

echo "==> 3/4 Creating strictly least-privilege Service Account (${DEPLOY_SA_EMAIL})..."
if ! gcloud iam service-accounts describe "${DEPLOY_SA_EMAIL}" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${DEPLOY_SA_NAME}" \
    --display-name="GitHub Actions Least-Privilege Deployer (No Secret Access)"
fi

# Artifact Registry writer + Cloud Run developer ONLY (ZERO Secret Manager access!)
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${DEPLOY_SA_EMAIL}" \
  --role="roles/artifactregistry.writer" >/dev/null

gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${DEPLOY_SA_EMAIL}" \
  --role="roles/run.developer" >/dev/null

# Allow attaching existing runtime SA to Cloud Run Job/Service ONLY
gcloud iam service-accounts add-iam-policy-binding "${RUNTIME_SA_EMAIL}" \
  --member="serviceAccount:${DEPLOY_SA_EMAIL}" \
  --role="roles/iam.serviceAccountUser" >/dev/null

echo "==> 4/4 Binding GitHub repo (${GITHUB_REPO}) to ${DEPLOY_SA_EMAIL}..."
PRINCIPAL="principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL_ID}/attribute.repository/${GITHUB_REPO}"
gcloud iam service-accounts add-iam-policy-binding "${DEPLOY_SA_EMAIL}" \
  --role="roles/iam.workloadIdentityUser" \
  --member="${PRINCIPAL}" >/dev/null

WIF_PROVIDER="projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL_ID}/providers/${PROVIDER_ID}"

echo ""
echo "======================================================================"
echo "SUCCESS! Add these 2 Repository Secrets in GitHub:"
echo "  https://github.com/${GITHUB_REPO}/settings/secrets/actions"
echo ""
echo "  1) Name:  GCP_WIF_PROVIDER"
echo "     Value: ${WIF_PROVIDER}"
echo ""
echo "  2) Name:  GCP_SA_EMAIL"
echo "     Value: ${DEPLOY_SA_EMAIL}"
echo "======================================================================"
