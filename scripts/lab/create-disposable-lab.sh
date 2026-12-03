#!/bin/bash
# Create the complete disposable lab from the checked-in Terraform definition.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
source "${HERE}/disposable.env"
[ ! -r "${HERE}/disposable.local.env" ] || source "${HERE}/disposable.local.env"

TOFU_DIR="${HERE}/disposable-tofu"
command -v tofu >/dev/null || { echo "tofu is required" >&2; exit 2; }
command -v openstack >/dev/null || { echo "openstack is required" >&2; exit 2; }
[ "${EXTERNAL_NETWORK}" != REPLACE_ME ] || { echo "set EXTERNAL_NETWORK in disposable.local.env" >&2; exit 2; }
[ -r "${SSH_PUBLIC_KEY}" ] || { echo "missing SSH public key: ${SSH_PUBLIC_KEY}" >&2; exit 2; }
export OS_CLIENT_TIMEOUT=${OS_CLIENT_TIMEOUT:-30}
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
  ' 75 openstack --os-cloud "${OS_CLOUD}" "$@"
}

if [ -r "${TOFU_DIR}/terraform.tfstate" ] && [ -n "$(tofu -chdir="${TOFU_DIR}" state list 2>/dev/null)" ]; then
  echo "Terraform state is not empty; resuming the existing partial create"
fi

external_name=
for attempt in $(seq 1 6); do
  if external_name=$(os_probe network show "${EXTERNAL_NETWORK}" -f value -c name); then
    break
  fi
  [ "${attempt}" -lt 6 ] || { echo "could not resolve external network after 6 attempts" >&2; exit 1; }
  echo "external-network lookup failed (attempt ${attempt}/6); retrying in 60 seconds" >&2
  sleep 60
done
mkdir -p "${STATE_DIR}"
tofu -chdir="${TOFU_DIR}" init
tofu_vars=(
  -var="cloud=${OS_CLOUD}" \
  -var="prefix=${PREFIX}" \
  -var="external_network_id=${EXTERNAL_NETWORK}" \
  -var="external_network_name=${external_name}" \
  -var="external_subnet_id=${EXTERNAL_SUBNET_ID:-}" \
  -var="builder_network_name=${BUILDER_NETWORK}" \
  -var="image_id=${IMAGE}" \
  -var="ssh_public_key=${SSH_PUBLIC_KEY}" \
  -var="builder_flavor=${BUILDER_FLAVOR}" \
  -var="bastion_flavor=${BASTION_FLAVOR}" \
  -var="controller_flavor=${CONTROL_PLANE_FLAVOR}" \
  -var="worker_flavor=${WORKER_FLAVOR}" \
  -var="builder_cidr=${BUILDER_CIDR}" \
  -var="airgap_cidr=${AIRGAP_CIDR}"
)

# A Nova create can succeed even when the provider's final status poll receives
# a transient proxy error. In that case OpenTofu records the ACTIVE server but
# marks it tainted, which would make the next retry destroy a healthy VM. Clear
# only compute taints whose exact recorded server ID is confirmed ACTIVE.
recover_active_compute_taints() {
  local address state server_id status
  local -a compute_addresses=(
    'openstack_compute_instance_v2.builder'
    'openstack_compute_instance_v2.bastion'
    'openstack_compute_instance_v2.nodes["cp0"]'
    'openstack_compute_instance_v2.nodes["cp1"]'
    'openstack_compute_instance_v2.nodes["cp2"]'
    'openstack_compute_instance_v2.nodes["wn0"]'
    'openstack_compute_instance_v2.nodes["wn1"]'
    'openstack_compute_instance_v2.nodes["wn2"]'
  )

  for address in "${compute_addresses[@]}"; do
    state=$(tofu -chdir="${TOFU_DIR}" state show -no-color "${address}" 2>/dev/null) || continue
    grep -q '(tainted)' <<<"${state}" || continue
    server_id=$(awk '$1 == "id" && $2 == "=" { print $3; exit }' <<<"${state}")
    [ -n "${server_id}" ] || continue
    status=$(os_probe server show "${server_id}" -f value -c status 2>/dev/null) || continue
    if [ "${status}" = ACTIVE ]; then
      echo "server ${server_id} for ${address} is ACTIVE; clearing false taint" >&2
      tofu -chdir="${TOFU_DIR}" untaint "${address}"
    fi
  done
}

# OpenStack occasionally returns transient 520/525 responses after accepting
# some concurrent requests. Terraform state makes apply resumable: retry the
# same plan and create only resources that are still missing.
applied=0
for attempt in $(seq 1 6); do
  if tofu -chdir="${TOFU_DIR}" apply -auto-approve "${tofu_vars[@]}"; then
    applied=1
    break
  fi
  recover_active_compute_taints
  [ "${attempt}" -lt 6 ] || break
  echo "Terraform apply failed (attempt ${attempt}/6); preserving state and retrying in 60 seconds" >&2
  sleep 60
done
[ "${applied}" -eq 1 ] || { echo "Terraform apply failed after 6 resumable attempts" >&2; exit 1; }

bash "${HERE}/render-disposable-inventory.sh"
echo "disposable Terraform lab created; generated deployment files are in ${STATE_DIR}/generated"
