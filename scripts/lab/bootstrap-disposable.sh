#!/bin/bash
# Bootstrap all state that a newly created disposable bastion does not retain.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
source "${HERE}/lab.env"
[ -n "${LAB_ENV:-}" ] || { echo "set LAB_ENV to the generated disposable lab.env" >&2; exit 2; }
source "${LAB_ENV}"
source "${HERE}/disposable.env"
[ ! -r "${HERE}/disposable.local.env" ] || source "${HERE}/disposable.local.env"

CLUSTER_NAME=${CLUSTER##*/}
ORG=${CLUSTER%%/*}
BOOTSTRAP_STATE=${STATE_DIR}/bootstrap.env
PACKAGE_MARKER=/opt/opencenter/.disposable-bastion-package-complete
LOCAL_CONFIG=${OPS_DIR}/clusters/blueprints/${ORG}/${CLUSTER_NAME}/${CLUSTER_NAME}-config.yaml
APP_CRED_NAME=${PREFIX}-cluster
mkdir -p "${OPS_DIR}" "$(dirname "${LOCAL_CONFIG}")"
chmod 700 "${STATE_DIR}" "${OPS_DIR}"
[ -r "${LOCAL_SITE}" ] && [ -r "${LOCAL_NODES}" ] || die "rendered site and node files are missing"

bastion_ssh "test -r ${DIST}/SHA256SUMS" || die "verified bundle is not present on the bastion"
bastion_ssh "cd ${DIST} && sha256sum --quiet -c SHA256SUMS"

# The services mirror is much larger than the bastion root disk.  Bind the
# registry path onto the disposable data volume before the package starts it.
on_bastion <<'EOF'
if ! mountpoint -q /var/lib/registry; then
  was_running=false
  sudo /usr/local/bin/nerdctl --namespace default inspect registry >/dev/null 2>&1 && {
    was_running=true
    sudo /usr/local/bin/nerdctl --namespace default stop registry >/dev/null
  }
  sudo install -d /opt/opencenter/data/registry /var/lib/registry
  sudo rsync -aHAX /var/lib/registry/ /opt/opencenter/data/registry/
  grep -qF '/opt/opencenter/data/registry /var/lib/registry none bind 0 0' /etc/fstab || \
    echo '/opt/opencenter/data/registry /var/lib/registry none bind 0 0' | sudo tee -a /etc/fstab >/dev/null
  sudo mount --bind /opt/opencenter/data/registry /var/lib/registry
  if [ "${was_running}" = true ]; then
    sudo /usr/local/bin/nerdctl --namespace default start registry >/dev/null
  fi
fi
EOF

# The bastion package creates its offline Python environment as its first
# action.  Cloud-init installs this on new disposable bastions; retain the
# preflight so an older already-created bastion can be resumed safely.
bastion_ssh 'probe=$(mktemp -d); if ! python3 -m venv "$probe/venv" >/dev/null 2>&1; then deadline=$((SECONDS + 300)); locks=(/var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock /var/cache/apt/archives/lock); while sudo fuser "${locks[@]}" >/dev/null 2>&1; do (( SECONDS < deadline )) || { echo "timed out waiting for bastion apt/dpkg locks"; sudo fuser -v "${locks[@]}" || true; exit 1; }; echo "waiting for bastion apt/dpkg activity to finish..."; sleep 5; done; sudo apt-get update && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv; rm -rf "$probe/venv"; python3 -m venv "$probe/venv"; fi; rm -rf "$probe"'

if bastion_ssh "test -e ${PACKAGE_MARKER}"; then
  log "bastion package already deployed; resuming post-package bootstrap"
else
  log "deploying the fresh bastion package"
  bastion_ssh "cd ${DIST} && ./zarf package deploy zarf-package-opencenter-airgap-bastion-amd64-main.tar.zst --confirm --set-variables BASTION_IP=${BASTION_IP} && sudo touch ${PACKAGE_MARKER}"
fi
bastion_scp -q "${LOCAL_SITE}" "${LOCAL_NODES}" "${BASTION}:/tmp/"

old_id=$(os application credential list -f value -c ID -c Name | awk -v n="${APP_CRED_NAME}" '$2 == n {print $1}')
[ -z "${old_id}" ] || os application credential delete "${old_id}"
cred_json=$(mktemp)
trap 'rm -f "${cred_json}"' EXIT
os application credential create "${APP_CRED_NAME}" --restricted \
  --role member --role reader --role load-balancer_member --role network_member --role creator \
  -f json > "${cred_json}"
chmod 600 "${cred_json}"
APP_CRED_ID=$(python3 -c 'import json,sys; d={k.lower():v for k,v in json.load(open(sys.argv[1])).items()}; print(d["id"])' "${cred_json}")
APP_CRED_SECRET=$(python3 -c 'import json,sys; d={k.lower():v for k,v in json.load(open(sys.argv[1])).items()}; print(d["secret"])' "${cred_json}")
python3 - "${cred_json}" <<'PY'
import json, sys
p = sys.argv[1]
d = {k.lower(): v for k, v in json.load(open(p)).items()}
with open(p, "w") as f:
    json.dump({"ID": d["id"], "Secret": d["secret"]}, f)
PY
bastion_scp -q "${cred_json}" "${BASTION}:/tmp/application-credential.json"

on_bastion <<EOF
export PATH=/opt/opencenter/bin:\$PATH
sudo install -d -o "\$(id -un)" -g "\$(id -gn)" \
  /opt/opencenter/secrets/openstack /opt/opencenter/secrets/keycloak \
  /opt/opencenter/secrets/harbor "$SITE_DIR"
mkdir -p "\$(dirname "$CONFIG_REL")"
install -m 600 /tmp/application-credential.json /opt/opencenter/secrets/openstack/application-credential.json
install -m 644 /tmp/site.yaml /tmp/nodes.yaml "$SITE_DIR/"
if [ ! -r "$CONFIG_REL" ]; then
  opencenter cluster init "$CLUSTER_NAME" --org "$ORG" --region dfw3 --type openstack --base-domain opencenter.test
fi
umask 077
[ -s /opt/opencenter/secrets/keycloak/admin.pw ] || openssl rand -hex 20 > /opt/opencenter/secrets/keycloak/admin.pw
for p in admin registry database; do
  [ -s /opt/opencenter/secrets/harbor/\$p.pw ] || openssl rand -hex 20 > /opt/opencenter/secrets/harbor/\$p.pw
done
[ -s ~/.ssh/airgap_deploy ] || ssh-keygen -q -t ed25519 -N '' -f ~/.ssh/airgap_deploy
/opt/opencenter/venv/bin/python /opt/opencenter/scripts/site_config.py --config "$CONFIG_REL" --site "$SITE_DIR/site.yaml"
EOF

deploy_pub=$(mktemp)
trap 'rm -f "${cred_json}" "${deploy_pub}"' EXIT
bastion_ssh 'cat ~/.ssh/airgap_deploy.pub' > "${deploy_pub}"
for ip in 11 12 13 14 15 16; do
  ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
    -o "ProxyCommand=${BASTION_RSH} -W %h:%p ${BASTION}" "ubuntu@10.253.0.${ip}" \
    "mkdir -p ~/.ssh && chmod 700 ~/.ssh && grep -qF '$(cat "${deploy_pub}")' ~/.ssh/authorized_keys || echo '$(cat "${deploy_pub}")' >> ~/.ssh/authorized_keys"
done

bastion_scp -q "${BASTION}:${CONFIG_REL}" "${LOCAL_CONFIG}"
chmod 600 "${LOCAL_CONFIG}"
for service in ${STORAGE_SERVICES}; do
  for try in 1 2 3; do
    "${OC}" --config-dir "${OPS_DIR}" --yes cluster service storage apply "${service}" \
      --cluster "${CLUSTER}" --backend s3 --s3-endpoint "${S3_ENDPOINT}" \
      --os-cloud "${OS_CLOUD}" --rotate-credentials && break
    [ "${try}" -lt 3 ] || die "storage bootstrap failed for ${service}"
    # Keystone/Cloudflare 520 responses advertise retry_after=60. Respect that
    # backoff instead of immediately adding more load during an API outage.
    sleep 60
  done
done
bastion_scp -q "${LOCAL_CONFIG}" "${BASTION}:${CONFIG_REL}"
bastion_ssh "chmod 600 ${CONFIG_REL}; touch /opt/opencenter/.disposable-bootstrap-complete"

# Persist identifiers before the fallible Neutron port updates. Teardown can
# then revoke every credential even if an API interruption stops this stage.
{
  printf 'APP_CRED_ID=%q\n' "${APP_CRED_ID}"
  access_keys=$(grep -oE '(s3_access_key_id|access_key_id|access_key): [0-9a-f]{32}' "${LOCAL_CONFIG}" | awk '{print $2}' | sort -u | tr '\n' ' ')
  printf 'EC2_ACCESS_KEYS=%q\n' "${access_keys}"
} > "${BOOTSTRAP_STATE}"
chmod 600 "${BOOTSTRAP_STATE}"

ARGS=()
for n in ${NODES}; do
  case "${n}" in cp*) ARGS+=(--control-plane);; wn*) ARGS+=(--worker);; esac
  ARGS+=("${SERVER_PREFIX}${n}${SERVER_SUFFIX}")
done
"${REPO_DIR}/scripts/deploy/openstack/prepare_preprovisioned_ports.sh" \
  --os-cloud "${OS_CLOUD}" --network "${NETWORK}" --subnet "${SUBNET}" --vip "${VIP}" \
  --subnet-nodes "${AIRGAP_CIDR}" --subnet-pods 10.42.0.0/16 --subnet-services 10.43.0.0/16 \
  --name-prefix "${PREFIX}-" "${ARGS[@]}"
log "fresh bastion config, secrets, storage credentials, node key and VIP are ready"
