#!/bin/bash
# OpenStack prerequisites for openCenter on PRE-PROVISIONED VMs.
#
# When openCenter-cli creates the VMs, gitops-base's openstack-nova module also
# prepares their networking for kube-vip (the Kubernetes API VIP). The air gap
# uses VMs that already exist, so this applies the same settings to them:
#
#   * a port "<prefix>vrrp" holding the API VIP (lib/floating-vip: reserves the
#     address so DHCP never hands it out). No floating IP: the air-gap subnet
#     has no router, so the VIP is the API endpoint.
#   * allowed-address-pairs on every node port (lib/openstack-compute), as in
#     openstack-nova main.tf: control planes [vip, nodes, pods, services],
#     workers [nodes, pods, services]. With port security on, Neutron otherwise
#     drops traffic for the VIP and for pod/service addresses.
#
# Run where the OpenStack API is reachable (connected side or bastion). Idempotent.
#
# Usage:
#   prepare_preprovisioned_ports.sh --os-cloud <profile> --network <id> --subnet <id> \
#       --vip <ip> --subnet-nodes <cidr> --subnet-pods <cidr> --subnet-services <cidr> \
#       --name-prefix <prefix> --control-plane <server> [...] --worker <server> [...]
set -euo pipefail

CLOUD="" NETWORK="" SUBNET="" VIP="" NODES="" PODS="" SERVICES="" PREFIX=""
CPS=() WORKERS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --os-cloud) CLOUD="$2"; shift 2 ;;
        --network) NETWORK="$2"; shift 2 ;;
        --subnet) SUBNET="$2"; shift 2 ;;
        --vip) VIP="$2"; shift 2 ;;
        --subnet-nodes) NODES="$2"; shift 2 ;;
        --subnet-pods) PODS="$2"; shift 2 ;;
        --subnet-services) SERVICES="$2"; shift 2 ;;
        --name-prefix) PREFIX="$2"; shift 2 ;;
        --control-plane) CPS+=("$2"); shift 2 ;;
        --worker) WORKERS+=("$2"); shift 2 ;;
        -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done
for v in CLOUD NETWORK SUBNET VIP NODES PODS SERVICES PREFIX; do
    [ -n "${!v}" ] || { echo "missing --$(echo "$v" | tr 'A-Z_' 'a-z-')" >&2; exit 2; }
done
[ "${#CPS[@]}" -gt 0 ] || { echo "at least one --control-plane is required" >&2; exit 2; }

os() { openstack --os-cloud "${CLOUD}" "$@"; }
log() { echo "[prepare-ports] $*"; }
os_retry() {
    local attempt
    for attempt in 1 2 3 4 5 6; do
        if os "$@"; then
            return 0
        fi
        [ "${attempt}" -lt 6 ] || return 1
        log "OpenStack request failed (attempt ${attempt}/6); retrying in 10 seconds" >&2
        sleep 10
    done
}

# --- API VIP port (reserved address, no floating IP)
VRRP_PORT="${PREFIX}vrrp"
vrrp_id=$(os_retry port list --name "${VRRP_PORT}" --network "${NETWORK}" -f value -c ID | head -1)
if [ -n "${vrrp_id}" ]; then
    have=$(os_retry port show "${vrrp_id}" -f json -c fixed_ips | python3 -c \
        "import json,sys; print(','.join(i['ip_address'] for i in json.load(sys.stdin)['fixed_ips']))")
    [ "${have}" = "${VIP}" ] || { echo "port ${VRRP_PORT} holds ${have}, not ${VIP}" >&2; exit 1; }
    log "VIP port ${VRRP_PORT} exists (${VIP})"
else
    for attempt in 1 2 3 4 5 6; do
        if os port create --network "${NETWORK}" --fixed-ip "subnet=${SUBNET},ip-address=${VIP}" \
            "${VRRP_PORT}" -f value -c id >/dev/null; then
            break
        fi
        # A proxy error can hide a successful create. Resolve by exact name and
        # network before retrying so we never create a duplicate VIP port.
        vrrp_id=$(os_retry port list --name "${VRRP_PORT}" --network "${NETWORK}" -f value -c ID | head -1)
        [ -z "${vrrp_id}" ] || break
        [ "${attempt}" -lt 6 ] || { echo "could not create ${VRRP_PORT}" >&2; exit 1; }
        log "VIP port create failed (attempt ${attempt}/6); retrying in 10 seconds" >&2
        sleep 10
    done
    log "created VIP port ${VRRP_PORT} (${VIP})"
fi

# --- allowed-address-pairs on node ports
node_port() {  # the server's port on the cluster network
    os_retry port list --server "$1" --network "${NETWORK}" -f value -c ID | head -1
}
set_pairs() {  # server, addresses...
    local server="$1"; shift
    local port; port=$(node_port "${server}")
    [ -n "${port}" ] || { echo "no port on network ${NETWORK} for ${server}" >&2; exit 1; }
    local args=()
    for a in "$@"; do args+=(--allowed-address "ip-address=${a}"); done
    # --no-allowed-address first: the set is exactly what openstack-nova defines.
    os_retry port set --no-allowed-address "${args[@]}" "${port}"
    log "${server}: allowed-address-pairs = $*"
}
for s in "${CPS[@]}"; do set_pairs "${s}" "${VIP}" "${NODES}" "${PODS}" "${SERVICES}"; done
for s in "${WORKERS[@]}"; do set_pairs "${s}" "${NODES}" "${PODS}" "${SERVICES}"; done
log "done"
