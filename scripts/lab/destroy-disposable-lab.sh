#!/bin/bash
# Delete Kubernetes-owned cloud resources, then destroy the Terraform lab.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
source "${HERE}/disposable.env"
[ ! -r "${HERE}/disposable.local.env" ] || source "${HERE}/disposable.local.env"
[ "${1:-}" = --yes ] || { echo "irreversible: re-run with --yes" >&2; exit 2; }

TOFU_DIR="${HERE}/disposable-tofu"
STATE="${TOFU_DIR}/terraform.tfstate"
[ -r "${STATE}" ] || { echo "missing Terraform state: ${STATE}" >&2; exit 1; }
command -v tofu >/dev/null || { echo "tofu is required" >&2; exit 2; }
command -v openstack >/dev/null || { echo "openstack is required" >&2; exit 2; }
os() { openstack --os-cloud "${OS_CLOUD}" "$@"; }

BOOTSTRAP_STATE=${STATE_DIR}/bootstrap.env
if [ -r "${BOOTSTRAP_STATE}" ]; then
  source "${BOOTSTRAP_STATE}"
  for access_key in ${EC2_ACCESS_KEYS:-}; do
    os ec2 credentials delete "${access_key}" 2>/dev/null || true
  done
  [ -z "${APP_CRED_ID:-}" ] || os application credential delete "${APP_CRED_ID}" 2>/dev/null || true
fi

work=$(mktemp -d)
trap 'rm -rf "${work}"' EXIT
volume_record=${STATE_DIR}/teardown-volume-ids
mkdir -p "${STATE_DIR}"
: > "${work}/volumes"
: > "${work}/loadbalancers"

# CSI volumes and Octavia load balancers are created by Kubernetes and are not
# in Terraform state. Record immutable IDs before deleting any VM.
if os server show "${PREFIX}-bastion" >/dev/null 2>&1; then
  bastion_mgmt_ip=$(os port list --server "${PREFIX}-bastion" --network "${BUILDER_NETWORK}" -f json -c "Fixed IP Addresses" |
    python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["Fixed IP Addresses"][0]["ip_address"])')
  # The disposable bastion intentionally reuses its fixed management IP after
  # every rebuild, but receives a new host key.  Keep this lifecycle SSH state
  # isolated from the workstation's persistent known_hosts file.
  ssh_args=(-o ConnectTimeout=20 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null)
  [ -z "${ACCESS_JUMP:-}" ] || ssh_args+=(-J "${ACCESS_JUMP}")
  if ! ssh "${ssh_args[@]}" "ubuntu@${bastion_mgmt_ip}" '
    export KUBECONFIG=$HOME/.config/opencenter/clusters/secrets/airgap/'"${PREFIX}"'/kubernetes/kubeconfig.yaml
    K=/opt/opencenter/bin/kubectl
    [ -x "$K" ] && [ -r "$KUBECONFIG" ] || { echo "kubectl or kubeconfig missing" >&2; exit 3; }
    "$K" get pv -o jsonpath="{range .items[*]}{.spec.csi.volumeHandle}{\"\\n\"}{end}"
  ' | sed '/^$/d' > "${work}/volumes"; then
    echo "refusing teardown: could not inventory Kubernetes CSI volumes through ${bastion_mgmt_ip}" >&2
    exit 1
  fi
  install -m 600 "${work}/volumes" "${volume_record}"
elif [ -r "${volume_record}" ]; then
  cp "${volume_record}" "${work}/volumes"
fi

network_id=$(tofu -chdir="${TOFU_DIR}" state show openstack_networking_network_v2.airgap 2>/dev/null | sed -n 's/^ *id *= *"\([^"]*\)"/\1/p' || true)
if [ -n "${network_id}" ]; then
  while read -r lb_id; do
    [ -n "${lb_id}" ] || continue
    [ "$(os loadbalancer show "${lb_id}" -f value -c vip_network_id 2>/dev/null || true)" = "${network_id}" ] \
      && printf '%s\n' "${lb_id}" >> "${work}/loadbalancers"
  done < <(os loadbalancer list -f value -c id)
fi

echo "recorded $(wc -l < "${work}/volumes" | tr -d ' ') CSI volume(s) and $(wc -l < "${work}/loadbalancers" | tr -d ' ') load balancer(s)"
while read -r lb_id; do
  [ -n "${lb_id}" ] && os loadbalancer delete --cascade "${lb_id}"
done < "${work}/loadbalancers"

# Octavia deletion is asynchronous. Do not ask Terraform to remove its VIP
# network until all recorded load balancers are actually absent.
for attempt in $(seq 1 40); do
  remaining=0
  while read -r lb_id; do
    [ -z "${lb_id}" ] || ! os loadbalancer show "${lb_id}" >/dev/null 2>&1 || remaining=$((remaining + 1))
  done < "${work}/loadbalancers"
  [ "${remaining}" -gt 0 ] || break
  [ "${attempt}" -lt 40 ] || { echo "load balancers still deleting after 10 minutes" >&2; exit 1; }
  sleep 15
done

# bootstrap-disposable.sh creates the keepalived/VRRP port outside Terraform.
# Remove these project-owned ports before Terraform attempts to delete the
# subnet. Neutron-owned ports (for example network:distributed metadata ports)
# are intentionally left for Neutron to remove with the network.
if [ -n "${network_id}" ]; then
  while read -r port_id port_name device_owner; do
    case "${port_name}" in
      "${PREFIX}-"*)
        [ -z "${device_owner}" ] || continue
        os port delete "${port_id}"
        ;;
    esac
  done < <(os port list --network "${network_id}" -f value -c ID -c Name -c 'Device Owner')
fi

# Swift SLO/DLO segment objects can make provider force_destroy race and return
# HTTP 409. Empty every managed container explicitly before Terraform removes
# the container resources.
while read -r container; do
  case "${container}" in
    "${PREFIX}-"*) os container delete --recursive "${container}" 2>/dev/null || true ;;
  esac
done < <(os container list -f value)

tofu_vars=(
  -var="cloud=${OS_CLOUD}" -var="prefix=${PREFIX}"
  -var="external_network_id=${EXTERNAL_NETWORK}"
  -var="external_network_name=$(os network show "${EXTERNAL_NETWORK}" -f value -c name)"
  -var="external_subnet_id=${EXTERNAL_SUBNET_ID:-}"
  -var="builder_network_name=${BUILDER_NETWORK}" -var="image_id=${IMAGE}"
  -var="ssh_public_key=${SSH_PUBLIC_KEY}" -var="builder_flavor=${BUILDER_FLAVOR}"
  -var="bastion_flavor=${BASTION_FLAVOR}" -var="controller_flavor=${CONTROL_PLANE_FLAVOR}"
  -var="worker_flavor=${WORKER_FLAVOR}" -var="builder_cidr=${BUILDER_CIDR}"
  -var="airgap_cidr=${AIRGAP_CIDR}"
)

# This can report dependencies while Octavia is deleting asynchronously. The
# second destroy below is authoritative and may not fail.
tofu -chdir="${TOFU_DIR}" destroy -auto-approve "${tofu_vars[@]}" || true

# VMs are now gone or detaching, so remove any recorded CSI volumes that the
# provisioner did not delete itself. Rackspace policy does not permit Cinder
# force_delete; a normal delete succeeds once each volume becomes available.
while read -r volume_id; do
  [ -n "${volume_id}" ] || continue
  if os volume show "${volume_id}" >/dev/null 2>&1; then
    for attempt in $(seq 1 40); do
      status=$(os volume show "${volume_id}" -f value -c status 2>/dev/null || true)
      [ "${status}" = available ] && break
      [ -z "${status}" ] && break
      [ "${attempt}" -lt 40 ] || { echo "volume did not become available: ${volume_id} (${status})" >&2; exit 1; }
      sleep 15
    done
    os volume show "${volume_id}" >/dev/null 2>&1 && os volume delete "${volume_id}"
  fi
done < "${work}/volumes"

tofu -chdir="${TOFU_DIR}" destroy -auto-approve "${tofu_vars[@]}"

fail=0
[ -z "$(tofu -chdir="${TOFU_DIR}" state list 2>/dev/null)" ] || { echo "Terraform state is not empty" >&2; fail=1; }
[ -z "$(os server list --name "^${PREFIX}-" -f value -c ID)" ] || { echo "matching servers remain" >&2; fail=1; }
[ -z "$(os network list --name "^${PREFIX}-" -f value -c ID)" ] || { echo "matching networks remain" >&2; fail=1; }
[ -z "$(os volume list --name "^${PREFIX}-" -f value -c ID)" ] || { echo "matching named volumes remain" >&2; fail=1; }
[ -z "$(os container list -f value | grep "^${PREFIX}-" || true)" ] || { echo "matching Swift containers remain" >&2; fail=1; }
while read -r volume_id; do
  [ -z "${volume_id}" ] || ! os volume show "${volume_id}" >/dev/null 2>&1 || { echo "recorded CSI volume remains: ${volume_id}" >&2; fail=1; }
done < "${work}/volumes"
[ "${fail}" -eq 0 ] || exit 1
rm -f "${BOOTSTRAP_STATE}"
rm -f "${volume_record}"
echo "disposable lab destroyed; Terraform state and all recorded cloud resources are absent"
