#!/bin/bash
# Bastion DNS and "internal endpoints" for an air-gapped openCenter cluster.
#
# * CoreDNS (container, BASTION_IP:53) is the site DNS for the cluster:
#     - <cluster domain>: wildcard A record -> the Gateway's load-balancer IP
#       (or the bastion until it is known), so auth./dashboard./... resolve.
#     - each --endpoint host (OpenStack API, Swift, ...): A record -> bastion.
# * nginx (container, BASTION_IP:443, stream + ssl_preread) forwards TLS for
#   exactly those endpoint hostnames to the real upstream, without terminating
#   TLS (upstream certificates pass through unchanged). Any other SNI name is
#   refused. Cluster nodes therefore reach the cloud APIs and object storage
#   as if they were customer-internal endpoints, while having no route out.
#
# In production the customer's DNS and internal endpoints replace both
# containers; the cluster configuration does not change.
#
# Usage:
#   start-endpoints.sh --bastion-ip 10.253.0.10 --cluster-domain airgap-dfw3.dfw3.opencenter.test \
#       [--gateway-ip 10.253.0.50] --endpoint keystone.api.dfw3.rackspacecloud.com [--endpoint ...]
set -euo pipefail

INSTALL_PATH="${INSTALL_PATH:-/opt/opencenter}"
REGISTRY="${REGISTRY:-}"
BASTION_IP="${BASTION_IP:-${ZARF_VAR_BASTION_IP:-}}"
CLUSTER_DOMAIN=""
GATEWAY_IP=""
ENDPOINTS=()
COREDNS_IMAGE="${COREDNS_IMAGE:-coredns/coredns:v1.12.4}"
NGINX_IMAGE="${NGINX_IMAGE:-library/nginx:1.30.0}"
CONF_DIR="${INSTALL_PATH}/data/endpoints"
NERDCTL="sudo /usr/local/bin/nerdctl --namespace default"

log() { echo "[start-endpoints] $*"; }
die() { echo "[start-endpoints] ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --bastion-ip) BASTION_IP="$2"; shift 2 ;;
        --cluster-domain) CLUSTER_DOMAIN="$2"; shift 2 ;;
        --gateway-ip) GATEWAY_IP="$2"; shift 2 ;;
        --endpoint) ENDPOINTS+=("$2"); shift 2 ;;
        --registry) REGISTRY="$2"; shift 2 ;;
        -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
done

[ -n "${BASTION_IP}" ] || die "--bastion-ip is required (the address the cluster nodes use)"
[ -n "${CLUSTER_DOMAIN}" ] || die "--cluster-domain is required"
# The endpoint list is saved, so a later run (e.g. deploy_services.sh setting
# --gateway-ip once the Gateway has its load-balancer IP) can omit it.
STATE="${CONF_DIR}/endpoints.list"
if [ "${#ENDPOINTS[@]}" -eq 0 ] && [ -s "${STATE}" ]; then
    mapfile -t ENDPOINTS < "${STATE}"
    log "reusing ${#ENDPOINTS[@]} endpoint(s) from ${STATE}"
fi
REGISTRY="${REGISTRY:-${BASTION_IP}:35000}"
TARGET_IP="${GATEWAY_IP:-${BASTION_IP}}"
valid_name='^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$'
[[ "${CLUSTER_DOMAIN}" =~ ${valid_name} ]] || die "invalid cluster domain: ${CLUSTER_DOMAIN}"
for host in "${ENDPOINTS[@]}"; do
    [[ "${host}" =~ ${valid_name} ]] || die "invalid endpoint hostname: ${host}"
done

sudo install -d -o "$(id -u)" -g "$(id -g)" "${CONF_DIR}"
if [ "${#ENDPOINTS[@]}" -gt 0 ]; then printf '%s\n' "${ENDPOINTS[@]}" > "${STATE}"; fi

# ---------------------------------------------------------------- CoreDNS
{
    echo "${CLUSTER_DOMAIN}:53 {"
    echo "    bind ${BASTION_IP}"
    echo "    template IN A ${CLUSTER_DOMAIN} {"
    echo "        answer \"{{ .Name }} 60 IN A ${TARGET_IP}\""
    echo "    }"
    echo "    template IN AAAA ${CLUSTER_DOMAIN} {"
    echo "        rcode NOERROR"
    echo "    }"
    echo "    errors"
    echo "    log"
    echo "}"
    if [ "${#ENDPOINTS[@]}" -gt 0 ]; then
        # One server block per endpoint name: only these exact names are
        # answered; everything else is refused (no recursion to the internet).
        for host in "${ENDPOINTS[@]}"; do
            echo "${host}:53 {"
            echo "    bind ${BASTION_IP}"
            echo "    template IN A ${host} {"
            echo "        match \"^${host//./\\.}\\.\$\""
            echo "        answer \"{{ .Name }} 60 IN A ${BASTION_IP}\""
            echo "    }"
            echo "    template IN AAAA ${host} {"
            echo "        rcode NOERROR"
            echo "    }"
            echo "    errors"
            echo "}"
        done
    fi
} > "${CONF_DIR}/Corefile.new"

# ---------------------------------------------------------------- nginx SNI
{
    echo "worker_processes 1;"
    echo "events { worker_connections 1024; }"
    echo "stream {"
    echo "    resolver 127.0.0.53 ipv6=off valid=60s;"
    echo "    map \$ssl_preread_server_name \$endpoint_upstream {"
    for host in "${ENDPOINTS[@]}"; do
        echo "        ${host} ${host}:443;"
    done
    echo "        default 127.0.0.1:1;"
    echo "    }"
    echo "    log_format sni '\$remote_addr [\$time_local] \$ssl_preread_server_name -> \$upstream_addr \$status';"
    echo "    access_log /dev/stdout sni;"
    echo "    server {"
    echo "        listen ${BASTION_IP}:443;"
    echo "        ssl_preread on;"
    echo "        proxy_connect_timeout 10s;"
    echo "        proxy_pass \$endpoint_upstream;"
    echo "    }"
    echo "}"
} > "${CONF_DIR}/nginx-endpoints.conf.new"

changed=false
for f in Corefile nginx-endpoints.conf; do
    if ! cmp -s "${CONF_DIR}/${f}.new" "${CONF_DIR}/${f}"; then
        mv "${CONF_DIR}/${f}.new" "${CONF_DIR}/${f}"
        changed=true
    else
        rm -f "${CONF_DIR}/${f}.new"
    fi
done
chmod 644 "${CONF_DIR}"/Corefile "${CONF_DIR}"/nginx-endpoints.conf

run() {  # name image args...
    local name="$1" image="$2"; shift 2
    if ${NERDCTL} ps --format '{{.Names}}' | grep -qx "${name}" && [ "${changed}" = false ]; then
        log "${name} already running"
        return
    fi
    ${NERDCTL} rm -f "${name}" >/dev/null 2>&1 || true
    ${NERDCTL} pull -q --insecure-registry "${REGISTRY}/${image}" >/dev/null 2>&1
    # nerdctl can report "cannot start a container that has stopped" when the
    # first start races the restart policy; judge by the running state, and
    # recreate once if it is not up.
    local attempt
    for attempt in 1 2; do
        ${NERDCTL} run -d --name "${name}" --restart always --network host "$@" "${REGISTRY}/${image}" >/dev/null 2>&1 || true
        sleep 3
        if ${NERDCTL} ps --format '{{.Names}}' | grep -qx "${name}"; then
            log "${name} started from ${REGISTRY}/${image}"; return
        fi
        ${NERDCTL} logs --tail 5 "${name}" 2>&1 | sed "s/^/[start-endpoints] ${name}: /" || true
        ${NERDCTL} rm -f "${name}" >/dev/null 2>&1 || true
    done
    die "${name} did not start"
}

# The CoreDNS image runs /coredns in / and reads ./Corefile by default.
run site-dns "${COREDNS_IMAGE}" -v "${CONF_DIR}/Corefile:/Corefile:ro"
run endpoint-forwarder "${NGINX_IMAGE}" -v "${CONF_DIR}/nginx-endpoints.conf:/etc/nginx/nginx.conf:ro"

sleep 2
answer=$(dig +short "@${BASTION_IP}" "probe.${CLUSTER_DOMAIN}" A 2>/dev/null | head -1 || true)
[ "${answer}" = "${TARGET_IP}" ] || die "site DNS did not answer probe.${CLUSTER_DOMAIN} with ${TARGET_IP} (got '${answer}')"
log "site DNS on ${BASTION_IP}:53: *.${CLUSTER_DOMAIN} -> ${TARGET_IP}; ${#ENDPOINTS[@]} endpoint name(s) -> ${BASTION_IP}"
log "endpoint forwarder on ${BASTION_IP}:443 for: ${ENDPOINTS[*]:-<none>}"
