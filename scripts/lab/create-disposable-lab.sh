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
[ "${BUILDER_NETWORK}" != REPLACE_ME ] || { echo "set BUILDER_NETWORK in disposable.local.env" >&2; exit 2; }
[ "${IMAGE}" != REPLACE_ME ] || { echo "set IMAGE in disposable.local.env" >&2; exit 2; }
[ -r "${SSH_PUBLIC_KEY}" ] || { echo "missing SSH public key: ${SSH_PUBLIC_KEY}" >&2; exit 2; }

if [ -r "${TOFU_DIR}/terraform.tfstate" ] && [ -n "$(tofu -chdir="${TOFU_DIR}" state list 2>/dev/null)" ]; then
  echo "Terraform state is not empty; destroy the existing disposable lab first" >&2
  exit 1
fi

external_name=$(openstack --os-cloud "${OS_CLOUD}" network show "${EXTERNAL_NETWORK}" -f value -c name)
mkdir -p "${STATE_DIR}"
tofu -chdir="${TOFU_DIR}" init
tofu -chdir="${TOFU_DIR}" apply -auto-approve \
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

bash "${HERE}/render-disposable-inventory.sh"
echo "disposable Terraform lab created; generated deployment files are in ${STATE_DIR}/generated"
