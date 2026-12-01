#!/bin/bash
# Create the cluster GitOps repository on the bastion Git server (Gitea) and a
# read-write SSH deploy key for it. Flux pulls the repository over ssh:// with
# this key; openCenter-cli expects an ssh:// (or https://) repository URL with
# gitops.auth.ssh.{private_key,public_key}. Idempotent.
#
# Usage: create-gitops-repo.sh <repo-name>
# Environment (optional):
#   INSTALL_PATH   default /opt/opencenter
#   BASTION_IP     node-facing bastion address (default ZARF_VAR_BASTION_IP)
#   GITEA_PORT     default 3000
#   GITEA_SSH_PORT default 2222
# Output: the key pair in ${INSTALL_PATH}/secrets/gitea/<repo>-deploy{,.pub}
#         and the values to put in the cluster config.
set -euo pipefail

REPO="${1:?usage: create-gitops-repo.sh <repo-name>}"
INSTALL_PATH="${INSTALL_PATH:-/opt/opencenter}"
GITEA_PORT="${GITEA_PORT:-3000}"
GITEA_SSH_PORT="${GITEA_SSH_PORT:-2222}"
BASTION_IP="${BASTION_IP:-${ZARF_VAR_BASTION_IP:-}}"
SECRETS_DIR="${INSTALL_PATH}/secrets/gitea"
GIT_USER="zarf-git-user"
PASSWORD_FILE="${SECRETS_DIR}/zarf-git-user.pw"
KEY="${SECRETS_DIR}/${REPO}-deploy"
API="http://127.0.0.1:${GITEA_PORT}/api/v1"

log() { echo "[create-gitops-repo] $*"; }
[ -n "${BASTION_IP}" ] || { log "set BASTION_IP to the node-facing bastion address"; exit 2; }
[ -s "${PASSWORD_FILE}" ] || { log "${PASSWORD_FILE} missing: run start-gitea.sh first"; exit 2; }
AUTH="${GIT_USER}:$(cat "${PASSWORD_FILE}")"

if curl -sf -u "${AUTH}" "${API}/repos/${GIT_USER}/${REPO}" >/dev/null; then
    log "repository ${GIT_USER}/${REPO} exists"
else
    log "creating repository ${GIT_USER}/${REPO}"
    curl -sf -u "${AUTH}" -H 'Content-Type: application/json' -X POST "${API}/user/repos" \
        -d "{\"name\":\"${REPO}\",\"private\":true,\"default_branch\":\"main\",\"auto_init\":false}" >/dev/null
fi

if [ ! -s "${KEY}" ]; then
    log "generating deploy key ${KEY}"
    (umask 077 && ssh-keygen -q -t ed25519 -N '' -C "flux@${REPO}" -f "${KEY}")
fi
chmod 600 "${KEY}"

PUB=$(awk '{print $1" "$2}' "${KEY}.pub")
if curl -sf -u "${AUTH}" "${API}/repos/${GIT_USER}/${REPO}/keys" \
        | python3 -c "import json,sys; sys.exit(0 if any(k['key'].split()[:2]==sys.argv[1].split() for k in json.load(sys.stdin)) else 1)" "${PUB}"; then
    log "deploy key already registered"
else
    log "registering read-write deploy key"
    curl -sf -u "${AUTH}" -H 'Content-Type: application/json' -X POST "${API}/repos/${GIT_USER}/${REPO}/keys" \
        -d "{\"title\":\"flux\",\"key\":\"${PUB}\",\"read_only\":false}" >/dev/null
fi

URL="ssh://git@${BASTION_IP}:${GITEA_SSH_PORT}/${GIT_USER}/${REPO}.git"
# A freshly recreated Gitea container has a new built-in SSH host key.  The
# authenticated local API check above establishes that this is our server, so
# refresh this one endpoint instead of leaving a stale key from an older lab.
KNOWN_HOSTS="${SECRETS_DIR}/known_hosts"
ssh-keygen -q -f "${KNOWN_HOSTS}" -R "[${BASTION_IP}]:${GITEA_SSH_PORT}" 2>/dev/null || true
ssh-keyscan -p "${GITEA_SSH_PORT}" "${BASTION_IP}" >> "${KNOWN_HOSTS}" 2>/dev/null
chmod 600 "${KNOWN_HOSTS}"
# Prove the key works before handing it to Flux.
GIT_SSH_COMMAND="ssh -i ${KEY} -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=${KNOWN_HOSTS}" \
    git ls-remote "${URL}" >/dev/null
log "ready: ${URL}"
echo "opencenter.gitops.repository.url: ${URL}"
echo "opencenter.gitops.auth.ssh.private_key: ${KEY}"
echo "opencenter.gitops.auth.ssh.public_key: ${KEY}.pub"
