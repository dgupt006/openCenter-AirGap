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
command -v jq >/dev/null || { echo "jq is required" >&2; exit 2; }
[ "${EXTERNAL_NETWORK}" != REPLACE_ME ] || { echo "set EXTERNAL_NETWORK in disposable.local.env" >&2; exit 2; }
[ "${BUILDER_NETWORK}" != REPLACE_ME ] || { echo "set BUILDER_NETWORK in disposable.local.env" >&2; exit 2; }
[ "${IMAGE}" != REPLACE_ME ] || { echo "set IMAGE in disposable.local.env" >&2; exit 2; }
os() { openstack --os-cloud "${OS_CLOUD}" "$@"; }
os_probe() {
  /usr/bin/perl -e '
    $seconds=shift;
    $pid=fork();
    die "fork failed: $!" unless defined $pid;
    exec @ARGV unless $pid;
    $SIG{ALRM}=sub { kill 9, $pid; waitpid($pid, 0); exit 124 };
    alarm $seconds;
    waitpid($pid, 0);
    $status=$?;
    alarm 0;
    exit($status == -1 ? 127 : $status >> 8);
  ' \
    25 openstack --os-cloud "${OS_CLOUD}" "$@"
}
export OS_CLIENT_TIMEOUT=${OS_CLIENT_TIMEOUT:-20}

# Do not mistake a transient service/API failure for an absent resource.  All
# destructive phases start only after the APIs they use answer successfully.
wait_for_cloud() {
  local attempt failed pid
  local -a pids
  for attempt in $(seq 1 20); do
    pids=()
    os_probe token issue -f value -c id >/dev/null 2>&1 & pids+=("$!")
    os_probe server list -f value -c ID >/dev/null 2>&1 & pids+=("$!")
    os_probe network list -f value -c ID >/dev/null 2>&1 & pids+=("$!")
    os_probe volume list -f value -c ID >/dev/null 2>&1 & pids+=("$!")
    os_probe loadbalancer list -f value -c id >/dev/null 2>&1 & pids+=("$!")
    os_probe container list -f value >/dev/null 2>&1 & pids+=("$!")
    failed=0
    for pid in "${pids[@]}"; do
      wait "${pid}" || failed=1
    done
    if [ "${failed}" -eq 0 ]; then
      return 0
    fi
    [ "${attempt}" -lt 20 ] || break
    echo "OpenStack APIs unavailable (attempt ${attempt}/20); retrying in 15 seconds" >&2
    sleep 15
  done
  echo "OpenStack APIs did not become healthy within 5 minutes; teardown state is preserved" >&2
  return 1
}

BOOTSTRAP_STATE=${STATE_DIR}/bootstrap.env

work=$(mktemp -d)
trap 'rm -rf "${work}"' EXIT
volume_record=${STATE_DIR}/teardown-volume-ids
loadbalancer_record=${STATE_DIR}/teardown-loadbalancer-ids
mkdir -p "${STATE_DIR}"
: > "${work}/volumes"
: > "${work}/loadbalancers"

# CSI volumes and Octavia load balancers are created by Kubernetes and are not
# in Terraform state. Record immutable IDs before deleting any VM.
if [ -r "${volume_record}" ]; then
  cp "${volume_record}" "${work}/volumes"
elif os server show "${PREFIX}-bastion" >/dev/null 2>&1; then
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
fi

network_id=$(tofu -chdir="${TOFU_DIR}" state show openstack_networking_network_v2.airgap 2>/dev/null | sed -n 's/^ *id *= *"\([^"]*\)"/\1/p' || true)
if [ -r "${loadbalancer_record}" ]; then
  cp "${loadbalancer_record}" "${work}/loadbalancers"
elif [ -n "${network_id}" ]; then
  os loadbalancer list -f value -c id > "${work}/all-loadbalancers"
  while read -r lb_id; do
    [ -n "${lb_id}" ] || continue
    vip_network_id=$(os loadbalancer show "${lb_id}" -f value -c vip_network_id)
    [ "${vip_network_id}" != "${network_id}" ] || printf '%s\n' "${lb_id}" >> "${work}/loadbalancers"
  done < "${work}/all-loadbalancers"
  install -m 600 "${work}/loadbalancers" "${loadbalancer_record}"
fi

echo "recorded $(wc -l < "${work}/volumes" | tr -d ' ') CSI volume(s) and $(wc -l < "${work}/loadbalancers" | tr -d ' ') load balancer(s)"
if [ -s "${work}/loadbalancers" ]; then
  os loadbalancer list -f value -c id > "${work}/current-loadbalancers"
  while read -r lb_id; do
    [ -n "${lb_id}" ] || continue
    grep -Fxq "${lb_id}" "${work}/current-loadbalancers" && os loadbalancer delete --cascade "${lb_id}"
  done < "${work}/loadbalancers"

  # Octavia deletion is asynchronous. Do not ask Terraform to remove its VIP
  # network until all recorded load balancers are actually absent.
  for attempt in $(seq 1 40); do
    os loadbalancer list -f value -c id > "${work}/current-loadbalancers"
    remaining=$(awk 'NR==FNR { wanted[$0]=1; next } ($0 in wanted) { count++ } END { print count+0 }' \
      "${work}/loadbalancers" "${work}/current-loadbalancers")
    [ "${remaining}" -gt 0 ] || break
    [ "${attempt}" -lt 40 ] || { echo "load balancers still deleting after 10 minutes" >&2; exit 1; }
    sleep 15
  done
fi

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
if tofu -chdir="${TOFU_DIR}" state list 2>/dev/null | grep -q '^openstack_objectstorage_container_v1\.services'; then
  while read -r container; do
    case "${container}" in
      "${PREFIX}-"*) os container delete --recursive "${container}" 2>/dev/null || true ;;
    esac
  done < <(os container list -f value)

  os container list -f value > "${work}/current-containers"
  while read -r address; do
    [ -n "${address}" ] || continue
    container=$(tofu -chdir="${TOFU_DIR}" state show "${address}" 2>/dev/null |
      sed -n 's/^ *id *= *"\([^"]*\)"/\1/p')
    [ -n "${container}" ] || continue
    if ! grep -Fxq "${container}" "${work}/current-containers"; then
      tofu -chdir="${TOFU_DIR}" state rm "${address}"
    fi
  done < <(tofu -chdir="${TOFU_DIR}" state list 2>/dev/null |
    grep '^openstack_objectstorage_container_v1\.services' || true)
fi

terraform_pending=$(tofu -chdir="${TOFU_DIR}" state list 2>/dev/null)
if [ -n "${terraform_pending}" ]; then
  external_network_name=
  for attempt in $(seq 1 6); do
    if external_network_name=$(os_probe network show "${EXTERNAL_NETWORK}" -f value -c name); then
      break
    fi
    [ "${attempt}" -lt 6 ] || { echo "could not resolve external network after 6 attempts" >&2; exit 1; }
    echo "external-network lookup failed (attempt ${attempt}/6); returning to the API health gate" >&2
    wait_for_cloud
  done

  tofu_vars=(
  -var="cloud=${OS_CLOUD}" -var="prefix=${PREFIX}"
  -var="external_network_id=${EXTERNAL_NETWORK}"
  -var="external_network_name=${external_network_name}"
  -var="external_subnet_id=${EXTERNAL_SUBNET_ID:-}"
  -var="builder_network_name=${BUILDER_NETWORK}" -var="image_id=${IMAGE}"
  -var="ssh_public_key=${SSH_PUBLIC_KEY}" -var="builder_flavor=${BUILDER_FLAVOR}"
  -var="bastion_flavor=${BASTION_FLAVOR}" -var="controller_flavor=${CONTROL_PLANE_FLAVOR}"
  -var="worker_flavor=${WORKER_FLAVOR}" -var="builder_cidr=${BUILDER_CIDR}"
  -var="airgap_cidr=${AIRGAP_CIDR}"
  )

# Cloud APIs can occasionally return retryable 5xx responses during refresh.
# Never proceed to CSI volume deletion until Terraform has actually removed
# the VMs; attached volumes cannot become available while their nodes exist.
  destroyed=0
  for attempt in $(seq 1 6); do
    wait_for_cloud
    if tofu -chdir="${TOFU_DIR}" destroy -auto-approve "${tofu_vars[@]}"; then
      destroyed=1
      break
    fi
    [ "${attempt}" -lt 6 ] || break
    echo "Terraform destroy attempt ${attempt}/6 failed; returning to the API health gate" >&2
  done
  [ "${destroyed}" -eq 1 ] || { echo "Terraform destroy failed after 6 healthy-API attempts; teardown state is preserved" >&2; exit 1; }
fi

# VMs are now gone or detaching, so remove any recorded CSI volumes that the
# provisioner did not delete itself. Query Cinder once per polling cycle rather
# than starting two CLI processes for every volume. A successful list proves
# absence; a timeout never does. Rackspace policy does not permit force_delete.
cp "${work}/volumes" "${work}/pending-volumes"
for attempt in $(seq 1 40); do
  if ! os_probe volume list -f json -c ID -c Status > "${work}/current-volumes" 2>/dev/null ||
    ! jq -e 'type == "array"' "${work}/current-volumes" >/dev/null; then
    echo "Cinder unavailable while checking recorded volumes (attempt ${attempt}/40)" >&2
    [ "${attempt}" -lt 40 ] || exit 1
    sleep 15
    continue
  fi

  : > "${work}/next-pending-volumes"
  : > "${work}/available-volumes"
  while read -r volume_id; do
    [ -n "${volume_id}" ] || continue
    status=$(jq -r --arg id "${volume_id}" '.[] | select(.ID == $id) | .Status' "${work}/current-volumes")
    [ -n "${status}" ] || continue
    printf '%s\n' "${volume_id}" >> "${work}/next-pending-volumes"
    [ "${status}" != available ] || printf '%s\n' "${volume_id}" >> "${work}/available-volumes"
  done < "${work}/pending-volumes"
  mv "${work}/next-pending-volumes" "${work}/pending-volumes"

  if [ -s "${work}/available-volumes" ]; then
    available_volumes=()
    while read -r volume_id; do available_volumes+=("${volume_id}"); done < "${work}/available-volumes"
    if ! os_probe volume delete "${available_volumes[@]}" >/dev/null 2>&1; then
      echo "Cinder rejected or timed out deleting available volumes; their IDs remain pending" >&2
    fi
  fi
  remaining=$(wc -l < "${work}/pending-volumes" | tr -d ' ')
  [ "${remaining}" -gt 0 ] || break
  echo "waiting for ${remaining} recorded CSI volume(s) to be deleted"
  [ "${attempt}" -lt 40 ] || { echo "recorded CSI volumes still remain after 10 minutes" >&2; exit 1; }
  sleep 15
done

fail=0
[ -z "$(tofu -chdir="${TOFU_DIR}" state list 2>/dev/null)" ] || { echo "Terraform state is not empty" >&2; fail=1; }
if ! os_probe volume list -f json -c ID -c Status > "${work}/verified-volumes" 2>/dev/null ||
  ! jq -e 'type == "array"' "${work}/verified-volumes" >/dev/null; then
  echo "could not verify Cinder inventory" >&2
  fail=1
else
  while read -r volume_id; do
    [ -n "${volume_id}" ] || continue
    if jq -e --arg id "${volume_id}" '.[] | select(.ID == $id)' "${work}/verified-volumes" >/dev/null; then
      echo "recorded CSI volume remains: ${volume_id}" >&2
      fail=1
    fi
  done < "${work}/volumes"
fi
[ "${fail}" -eq 0 ] || exit 1
if [ -r "${BOOTSTRAP_STATE}" ]; then
  source "${BOOTSTRAP_STATE}"
  for access_key in ${EC2_ACCESS_KEYS:-}; do
    os_probe ec2 credentials delete "${access_key}" 2>/dev/null || true
  done
  [ -z "${APP_CRED_ID:-}" ] || os_probe application credential delete "${APP_CRED_ID}" 2>/dev/null || true
fi
rm -f "${BOOTSTRAP_STATE}"
rm -f "${volume_record}"
rm -f "${loadbalancer_record}"
echo "disposable lab destroyed; Terraform state and all recorded cloud resources are absent"
