#!/bin/bash
# Start the bastion Git server (Gitea) used by Zarf and Flux.
#
# Runs as a container next to the bastion registry and nginx, with its data on
# the install volume. Zarf pushes gitops-base here (zarf init --git-url) and
# Flux pulls the cluster GitOps repository from here. Idempotent.
#
# Inputs (environment, all optional):
#   INSTALL_PATH   default /opt/opencenter
#   BASTION_IP     address the nodes use to reach the bastion (default: first
#                  address of the interface holding the default/first route)
#   GITEA_PORT     default 3000
#   GITEA_SSH_PORT default 2222 (built-in SSH server, user "git")
set -euo pipefail

INSTALL_PATH="${INSTALL_PATH:-/opt/opencenter}"
GITEA_PORT="${GITEA_PORT:-3000}"
# Built-in SSH server (rootless image): Flux pulls the cluster repo over ssh://
GITEA_SSH_PORT="${GITEA_SSH_PORT:-2222}"
LOCK="${INSTALL_PATH}/services/services.lock.json"
TARBALL="${INSTALL_PATH}/bastion-images/gitea.tar"
DATA_DIR="${INSTALL_PATH}/data/gitea"
SECRETS_DIR="${INSTALL_PATH}/secrets/gitea"
PASSWORD_FILE="${SECRETS_DIR}/zarf-git-user.pw"
GIT_USER="zarf-git-user"
NERDCTL="sudo /usr/local/bin/nerdctl --namespace default"

log() { echo "[start-gitea] $*"; }

# The address the cluster nodes use. Zarf exports the package variable to
# actions as ZARF_VAR_BASTION_IP; a bastion may have several interfaces (e.g.
# a separate build/uplink network), so auto-detection is only a fallback.
BASTION_IP="${BASTION_IP:-${ZARF_VAR_BASTION_IP:-}}"
if [ -z "${BASTION_IP}" ]; then
    BASTION_IP=$(hostname -I | awk '{print $1}')
    log "WARNING: BASTION_IP not set; guessing ${BASTION_IP}. Pass --set-variables BASTION_IP=<node-facing IP>."
fi

# Image tag recorded at build time; the tarball was exported from that tag at
# the digest recorded next to it in the lock (verified by the build).
IMAGE=$(python3 -c "
import json
lock = json.load(open('${LOCK}'))
print(next(i for i in lock['bastion_images'] if i['name'] == 'gitea')['image'].split('@', 1)[0])
")

if ! ${NERDCTL} image inspect "${IMAGE}" >/dev/null 2>&1; then
    log "Loading ${TARBALL}"
    ${NERDCTL} load -i "${TARBALL}" >/dev/null
fi

sudo mkdir -p "${DATA_DIR}/data" "${DATA_DIR}/config" "${SECRETS_DIR}"
sudo chown -R 1000:1000 "${DATA_DIR}"
sudo chown "$(id -u):$(id -g)" "${SECRETS_DIR}"
chmod 700 "${SECRETS_DIR}"

if ${NERDCTL} ps --format '{{.Names}}' | grep -qx gitea; then
    log "gitea already running"
else
    ${NERDCTL} rm -f gitea >/dev/null 2>&1 || true
    log "Starting gitea on ${BASTION_IP}:${GITEA_PORT}"
    ${NERDCTL} run -d --name gitea --restart always --network host \
        -e GITEA__server__HTTP_PORT="${GITEA_PORT}" \
        -e GITEA__server__ROOT_URL="http://${BASTION_IP}:${GITEA_PORT}/" \
        -e GITEA__server__DOMAIN="${BASTION_IP}" \
        -e GITEA__server__SSH_DOMAIN="${BASTION_IP}" \
        -e GITEA__server__START_SSH_SERVER=true \
        -e GITEA__server__SSH_PORT="${GITEA_SSH_PORT}" \
        -e GITEA__server__SSH_LISTEN_PORT="${GITEA_SSH_PORT}" \
        -e GITEA__server__OFFLINE_MODE=true \
        -e GITEA__database__DB_TYPE=sqlite3 \
        -e GITEA__security__INSTALL_LOCK=true \
        -e GITEA__service__DISABLE_REGISTRATION=true \
        -e GITEA__repository__ENABLE_PUSH_CREATE_USER=true \
        -v "${DATA_DIR}/data:/var/lib/gitea" \
        -v "${DATA_DIR}/config:/etc/gitea" \
        "${IMAGE}" >/dev/null
fi

for _ in $(seq 1 60); do
    curl -sf "http://127.0.0.1:${GITEA_PORT}/api/healthz" >/dev/null && break
    sleep 2
done
curl -sf "http://127.0.0.1:${GITEA_PORT}/api/healthz" >/dev/null || { log "gitea did not become healthy"; exit 1; }

if [ ! -s "${PASSWORD_FILE}" ]; then
    (umask 077 && openssl rand -hex 20 > "${PASSWORD_FILE}")
fi
PASSWORD=$(cat "${PASSWORD_FILE}")
if ! curl -sf -u "${GIT_USER}:${PASSWORD}" "http://127.0.0.1:${GITEA_PORT}/api/v1/user" >/dev/null; then
    if ${NERDCTL} exec gitea gitea admin user list 2>/dev/null | awk 'NR>1 {print $2}' | grep -qx "${GIT_USER}"; then
        # User exists (e.g. data dir reused) but the stored password differs:
        # the password file is the source of truth.
        log "Resetting password of existing Git push user ${GIT_USER}"
        ${NERDCTL} exec gitea gitea admin user change-password --username "${GIT_USER}" \
            --password "${PASSWORD}" --must-change-password=false >/dev/null
    else
        log "Creating Git push user ${GIT_USER}"
        ${NERDCTL} exec gitea gitea admin user create --username "${GIT_USER}" --password "${PASSWORD}" \
            --email "${GIT_USER}@airgap.local" --admin --must-change-password=false >/dev/null
    fi
fi
curl -sf -u "${GIT_USER}:${PASSWORD}" "http://127.0.0.1:${GITEA_PORT}/api/v1/user" >/dev/null
log "gitea ready: http://${BASTION_IP}:${GITEA_PORT} (user ${GIT_USER}, password in ${PASSWORD_FILE})"
