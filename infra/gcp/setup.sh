#!/usr/bin/env bash
# One-time GCP setup for the Redline deploy pipeline (.github/workflows/deploy.yml).
#
# Creates, if missing: APIs, an Artifact Registry repo, a Cloud SQL Postgres 16
# instance + database + user, Secret Manager secrets, three service accounts with
# their roles, Workload Identity Federation for GitHub Actions, firewall rules and
# the target-app VM. Safe to re-run: existing resources are left as they are.
#
# Usage (needs Owner or Editor + Project IAM Admin on the project):
#   PROJECT_ID=my-team-project ./infra/gcp/setup.sh
#
# Costs money: Cloud SQL bills while the instance exists, even when idle, and so
# does the VM while it runs. Billing must be enabled on the project.
set -euo pipefail

: "${PROJECT_ID:?set PROJECT_ID to the team GCP project id}"
REGION="${REGION:-us-east1}"
ZONE="${ZONE:-${REGION}-b}"
GITHUB_REPO="${GITHUB_REPO:-BMC-YK/redline-sim}"
AR_REPO="${AR_REPO:-redline}"
SQL_INSTANCE="${SQL_INSTANCE:-redline-db}"
SQL_TIER="${SQL_TIER:-db-f1-micro}"
DB_NAME="${DB_NAME:-redline}"
DB_USER="${DB_USER:-redline}"
VM_NAME="${VM_NAME:-redline-target}"
VM_MACHINE_TYPE="${VM_MACHINE_TYPE:-e2-small}"
WIF_POOL="${WIF_POOL:-github}"
WIF_PROVIDER="${WIF_PROVIDER:-github}"

DEPLOYER_SA_ID="${DEPLOYER_SA_ID:-redline-deployer}"
RUNTIME_SA_ID="${RUNTIME_SA_ID:-redline-runtime}"
VM_SA_ID="${VM_SA_ID:-redline-vm}"
DEPLOYER_SA="${DEPLOYER_SA_ID}@${PROJECT_ID}.iam.gserviceaccount.com"
RUNTIME_SA="${RUNTIME_SA_ID}@${PROJECT_ID}.iam.gserviceaccount.com"
VM_SA="${VM_SA_ID}@${PROJECT_ID}.iam.gserviceaccount.com"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

gc() { gcloud --project "$PROJECT_ID" --quiet "$@"; }
step() { printf '\n==> %s\n' "$*"; }
# Random value safe inside a URL (hex only), so DATABASE_URL never needs escaping.
random_hex() { openssl rand -hex 24; }

PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"

step "Enabling APIs"
gc services enable \
  run.googleapis.com sqladmin.googleapis.com artifactregistry.googleapis.com \
  compute.googleapis.com secretmanager.googleapis.com iam.googleapis.com \
  iamcredentials.googleapis.com sts.googleapis.com cloudresourcemanager.googleapis.com \
  iap.googleapis.com firebase.googleapis.com firebasehosting.googleapis.com

step "Artifact Registry repository ${AR_REPO}"
gc artifacts repositories describe "$AR_REPO" --location "$REGION" >/dev/null 2>&1 ||
  gc artifacts repositories create "$AR_REPO" --repository-format docker --location "$REGION" \
    --description "Redline container images"

step "Cloud SQL instance ${SQL_INSTANCE} (this one takes several minutes)"
gc sql instances describe "$SQL_INSTANCE" >/dev/null 2>&1 ||
  gc sql instances create "$SQL_INSTANCE" --database-version POSTGRES_16 --edition enterprise \
    --tier "$SQL_TIER" --region "$REGION" --storage-size 10 --availability-type zonal
gc sql databases describe "$DB_NAME" --instance "$SQL_INSTANCE" >/dev/null 2>&1 ||
  gc sql databases create "$DB_NAME" --instance "$SQL_INSTANCE"
SQL_CONNECTION="${PROJECT_ID}:${REGION}:${SQL_INSTANCE}"

# Creates a secret with the given value if it doesn't exist yet. Never overwrites.
ensure_secret() {
  local name="$1" value="$2"
  if ! gc secrets describe "$name" >/dev/null 2>&1; then
    gc secrets create "$name" --replication-policy automatic
    printf '%s' "$value" | gc secrets versions add "$name" --data-file=-
    echo "created secret ${name}"
  fi
}

step "Database user and secrets"
if ! gc secrets describe database-url >/dev/null 2>&1; then
  db_password="$(random_hex)"
  if gc sql users list --instance "$SQL_INSTANCE" --format='value(name)' | grep -qx "$DB_USER"; then
    gc sql users set-password "$DB_USER" --instance "$SQL_INSTANCE" --password "$db_password"
  else
    gc sql users create "$DB_USER" --instance "$SQL_INSTANCE" --password "$db_password"
  fi
  # Cloud Run reaches Cloud SQL through a unix socket under /cloudsql/.
  ensure_secret database-url \
    "postgresql+psycopg://${DB_USER}:${db_password}@/${DB_NAME}?host=/cloudsql/${SQL_CONNECTION}"
fi
ensure_secret target-admin-token "$(random_hex)"
ensure_secret target-service-token "$(random_hex)"
ensure_secret target-db-password "$(random_hex)"

step "Service accounts"
for sa in "${DEPLOYER_SA_ID}":"GitHub Actions deploys" "${RUNTIME_SA_ID}":"Control plane (Cloud Run)" \
  "${VM_SA_ID}":"Target app VM"; do
  id="${sa%%:*}"
  gc iam service-accounts describe "${id}@${PROJECT_ID}.iam.gserviceaccount.com" >/dev/null 2>&1 ||
    gc iam service-accounts create "$id" --display-name "${sa#*:}"
done

grant() { # member role
  gc projects add-iam-policy-binding "$PROJECT_ID" --member "$1" --role "$2" \
    --condition None >/dev/null
}
step "IAM roles"
for role in roles/artifactregistry.writer roles/run.admin roles/compute.viewer \
  roles/compute.osAdminLogin roles/iap.tunnelResourceAccessor roles/firebasehosting.admin \
  roles/serviceusage.serviceUsageConsumer; do
  grant "serviceAccount:${DEPLOYER_SA}" "$role"
done
for role in roles/cloudsql.client roles/secretmanager.secretAccessor; do
  grant "serviceAccount:${RUNTIME_SA}" "$role"
done
for role in roles/artifactregistry.reader roles/secretmanager.secretAccessor \
  roles/logging.logWriter; do
  grant "serviceAccount:${VM_SA}" "$role"
done
# The deployer deploys Cloud Run as the runtime SA, and SSHes to a VM running as the VM SA.
for sa in "$RUNTIME_SA" "$VM_SA"; do
  gc iam service-accounts add-iam-policy-binding "$sa" \
    --member "serviceAccount:${DEPLOYER_SA}" --role roles/iam.serviceAccountUser >/dev/null
done

step "Workload Identity Federation for ${GITHUB_REPO} (no JSON keys)"
gc iam workload-identity-pools describe "$WIF_POOL" --location global >/dev/null 2>&1 ||
  gc iam workload-identity-pools create "$WIF_POOL" --location global \
    --display-name "GitHub Actions"
gc iam workload-identity-pools providers describe "$WIF_PROVIDER" --location global \
  --workload-identity-pool "$WIF_POOL" >/dev/null 2>&1 ||
  gc iam workload-identity-pools providers create-oidc "$WIF_PROVIDER" --location global \
    --workload-identity-pool "$WIF_POOL" --display-name "GitHub" \
    --issuer-uri "https://token.actions.githubusercontent.com" \
    --attribute-mapping "google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref" \
    --attribute-condition "assertion.repository == '${GITHUB_REPO}' && assertion.ref == 'refs/heads/main'"
WIF_PROVIDER_NAME="projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${WIF_POOL}/providers/${WIF_PROVIDER}"
gc iam service-accounts add-iam-policy-binding "$DEPLOYER_SA" --role roles/iam.workloadIdentityUser \
  --member "principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${WIF_POOL}/attribute.repository/${GITHUB_REPO}" \
  >/dev/null

step "Firewall rules"
# SSH only through Identity-Aware Proxy (Google's fixed range), never from the internet.
gc compute firewall-rules describe redline-allow-iap-ssh >/dev/null 2>&1 ||
  gc compute firewall-rules create redline-allow-iap-ssh --network default --direction INGRESS \
    --allow tcp:22 --source-ranges 35.235.240.0/20 --target-tags redline-target
# Target services (8001-8003) and loadgen control (8090) only from inside the VPC: the
# control plane reaches them through Cloud Run Direct VPC egress.
gc compute firewall-rules describe redline-allow-target-internal >/dev/null 2>&1 ||
  gc compute firewall-rules create redline-allow-target-internal --network default \
    --direction INGRESS --allow tcp:8001-8003,tcp:8090 --source-ranges 10.128.0.0/9 \
    --target-tags redline-target

step "Static internal IP for ${VM_NAME}"
# The control plane reaches the VM's services on this address (deploy.yml looks it up).
gc compute addresses describe "${VM_NAME}-internal" --region "$REGION" >/dev/null 2>&1 ||
  gc compute addresses create "${VM_NAME}-internal" --region "$REGION" --subnet default
VM_INTERNAL_IP="$(gc compute addresses describe "${VM_NAME}-internal" --region "$REGION" \
  --format 'value(address)')"

step "Target VM ${VM_NAME}"
gc compute instances describe "$VM_NAME" --zone "$ZONE" >/dev/null 2>&1 ||
  gc compute instances create "$VM_NAME" --zone "$ZONE" --machine-type "$VM_MACHINE_TYPE" \
    --image-family debian-12 --image-project debian-cloud --boot-disk-size 20GB \
    --private-network-ip "$VM_INTERNAL_IP" \
    --tags redline-target --service-account "$VM_SA" --scopes cloud-platform \
    --metadata enable-oslogin=TRUE,redline-region="$REGION" \
    --metadata-from-file startup-script="${SCRIPT_DIR}/../vm/startup.sh"

cat <<EOF

Done. Two manual steps left:

1. Add Firebase to the project (once), e.g. with the Firebase CLI:
     npx firebase-tools projects:addfirebase ${PROJECT_ID}

2. Set these GitHub repository variables (Settings > Secrets and variables > Actions >
   Variables), or run the gh commands below. None of them are secrets.

gh variable set GCP_PROJECT_ID --body "${PROJECT_ID}"
gh variable set GCP_REGION --body "${REGION}"
gh variable set GCP_ZONE --body "${ZONE}"
gh variable set GCP_WIF_PROVIDER --body "${WIF_PROVIDER_NAME}"
gh variable set GCP_DEPLOYER_SA --body "${DEPLOYER_SA}"
gh variable set GCP_RUNTIME_SA --body "${RUNTIME_SA}"
gh variable set CLOUD_SQL_CONNECTION --body "${SQL_CONNECTION}"
gh variable set TARGET_VM_NAME --body "${VM_NAME}"

The deploy workflow stays skipped until GCP_PROJECT_ID is set.
EOF
