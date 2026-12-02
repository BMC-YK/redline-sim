#!/usr/bin/env bash
# GCE startup script for the target-app VM (runs as root on every boot).
#
# Installs Docker + the compose plugin, lets Docker pull from Artifact Registry
# using the VM's service account, and writes the target app's secrets from
# Secret Manager into /opt/redline/.env. The deploy workflow then copies the
# compose files to /opt/redline and runs `docker compose up -d`.
set -euo pipefail

APP_DIR=/opt/redline
METADATA=http://metadata.google.internal/computeMetadata/v1

metadata() { curl -fsS -H "Metadata-Flavor: Google" "${METADATA}/$1"; }

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  # Docker's own apt repository: Debian's docker.io package has no compose v2 plugin.
  apt-get update -q
  apt-get install -yq ca-certificates curl gnupg
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  # shellcheck source=/dev/null
  codename="$(. /etc/os-release && echo "$VERSION_CODENAME")"
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian ${codename} stable" \
    >/etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get install -yq docker-ce docker-ce-cli containerd.io docker-compose-plugin
  systemctl enable --now docker
fi

region="$(metadata instance/attributes/redline-region)"
gcloud auth configure-docker "${region}-docker.pkg.dev" --quiet

secret() { gcloud secrets versions access latest --secret "$1" --quiet; }

install -d -m 0750 "$APP_DIR"
umask 077
{
  echo "ADMIN_TOKEN=$(secret target-admin-token)"
  echo "SERVICE_TOKEN=$(secret target-service-token)"
  echo "TARGET_DB_PASSWORD=$(secret target-db-password)"
} >"${APP_DIR}/.env.tmp"
mv "${APP_DIR}/.env.tmp" "${APP_DIR}/.env"

# After a reboot, bring back whatever the last deploy started.
if [[ -f "${APP_DIR}/docker-compose.vm.yml" && -f "${APP_DIR}/deploy.env" ]]; then
  cd "$APP_DIR"
  docker compose --env-file .env --env-file deploy.env \
    -f docker-compose.vm.yml -f docker-compose.deploy.yml up -d
fi
