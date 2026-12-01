#!/bin/bash
# Build the Kubernetes cluster on existing VMs the way openCenter-cli does, offline.
#
# Same steps and inputs as `opencenter cluster deploy` (provider openstack,
# deployment.method kubespray) after the VMs exist:
#   1. openCenter-cli render (cluster main.tf, Calico values) from the site config
#   2. OpenTofu: gitops-base kubespray-cluster module -> Kubespray inventory
#      (render_kubespray_inventory.py swaps the openstack-nova outputs for the
#      given nodes and API VIP; bundled module + provider mirror, no network)
#   3. air-gap group_vars: offline.yml (bastion registry/files mirrors) and site DNS
#   4. node prep, offline repos, OS hardening (openstack/ansible-hardening, as the CLI)
#   5. Kubespray cluster.yml [-e @k8s_hardening.yml]
#   6. kubeconfig from the first control plane, server -> https://<VIP>:<api port>
#   7. Calico: operator CRDs + tigera-operator chart with the overlay values
#   8. CoreDNS toleration for node.cloudprovider.kubernetes.io/uninitialized
# The OpenStack CCM then comes up through Flux (deploy_services.sh) and clears
# the uninitialized taint, as in the CLI flow.
#
# Prerequisites: bastion package deployed; VIP port and allowed-address-pairs
# (scripts/deploy/openstack/prepare_preprovisioned_ports.sh).
#
# Usage: deploy_cluster.sh --cluster <org>/<name> --bastion-ip <ip> --nodes nodes.yaml [--site site.yaml]
set -euo pipefail

INSTALL_PATH="${INSTALL_PATH:-/opt/opencenter}"
PY="${INSTALL_PATH}/venv/bin/python"
SCRIPTS="${INSTALL_PATH}/scripts"
ASSETS="${INSTALL_PATH}/cluster-assets"
LOCK="${INSTALL_PATH}/services/services.lock.json"
SSH_KEY="${SSH_KEY:-${HOME}/.ssh/airgap_deploy}"
export PATH="${INSTALL_PATH}/bin:${PATH}"

CLUSTER="" BASTION_IP="" NODES="" SITE="" RERUN_KUBESPRAY=false
while [ $# -gt 0 ]; do
    case "$1" in
        --cluster) CLUSTER="$2"; shift 2 ;;
        --bastion-ip) BASTION_IP="$2"; shift 2 ;;
        --nodes) NODES="$2"; shift 2 ;;
        --site) SITE="$2"; shift 2 ;;
        --rerun-kubespray) RERUN_KUBESPRAY=true; shift ;;
        -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done
[ -n "${CLUSTER}" ] && [ -n "${BASTION_IP}" ] && [ -n "${NODES}" ] \
    || { echo "--cluster, --bastion-ip and --nodes are required" >&2; exit 2; }
ORG="${CLUSTER%%/*}" NAME="${CLUSTER##*/}"
CONFIG="${HOME}/.config/opencenter/clusters/blueprints/${ORG}/${NAME}/${NAME}-config.yaml"
log() { echo "[deploy-cluster] $*"; }
die() { echo "[deploy-cluster] ERROR: $*" >&2; exit 1; }
run_logged() {
    local logf="/tmp/deploy-cluster-$1.log"; shift
    log "$*" | cut -c1-200
    "$@" >"${logf}" 2>&1 || { tail -40 "${logf}"; die "$1 failed (log ${logf})"; }
}
cfg() {
    "${PY}" - "${CONFIG}" "$1" <<'EOF'
import sys, yaml
v = yaml.safe_load(open(sys.argv[1]))
for k in sys.argv[2].split("."):
    v = (v or {}).get(k) if isinstance(v, dict) else None
print("" if v is None else (str(v).lower() if isinstance(v, bool) else v))
EOF
}
[ -f "${CONFIG}" ] || die "cluster config ${CONFIG} not found"
[ -d "${ASSETS}/kubespray-module" ] || die "${ASSETS} missing (bastion package)"

# Calico is installed immediately after Kubespray.  Fail before spending hours
# building a cluster if the services package was not mirrored first.  This is
# deliberately checked here as well as in the orchestration script because
# deploy_cluster.sh is commonly run directly while recovering a lab.
REGISTRY="${BASTION_IP}:35000"
MISSING_IMAGES=()
while IFS=$'\t' read -r repo ref; do
    [ -n "${repo}" ] || continue
    if ! curl -fsS -o /dev/null \
        -H 'Accept: application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json' \
        "http://${REGISTRY}/v2/${repo}/manifests/${ref}"; then
        MISSING_IMAGES+=("${repo}:${ref}")
    fi
done < <("${PY}" - "${LOCK}" <<'EOF'
import json, sys

for image in json.load(open(sys.argv[1]))["images"]:
    if not image.startswith(("quay.io/calico/", "quay.io/tigera/operator:")):
        continue
    name, ref = image.rsplit(":", 1)
    print(f"{name.split('/', 1)[1]}\t{ref}")
EOF
)
if [ "${#MISSING_IMAGES[@]}" -gt 0 ]; then
    printf '[deploy-cluster] missing required registry image: %s\n' "${MISSING_IMAGES[@]}" >&2
    die "service images are not mirrored; run deploy_services.sh --mirror-only --bundle <bundle> before Kubernetes"
fi
log "verified mirrored Calico images in ${REGISTRY}"

# ---- 1. site values + openCenter-cli render ---------------------------------
[ -z "${SITE}" ] || "${PY}" "${SCRIPTS}/site_config.py" --config "${CONFIG}" --site "${SITE}"
GITOPS_DIR=$(cfg opencenter.gitops.repository.local_dir)
CLI_TF="${GITOPS_DIR}/infrastructure/clusters/${NAME}/main.tf"
CALICO_VALUES="${GITOPS_DIR}/applications/overlays/${NAME}/services/calico/helm-values/override_values.yaml"
# Always re-render so site changes reach main.tf and the Calico values. rc08
# re-renders only with --force, which leaves <file>.bak-<ts> copies (git or
# the previous render holds the old content) and overwrites deploy_services.sh's
# air-gap patch, which that script re-applies.
if [ -f "${GITOPS_DIR}/applications/overlays/${NAME}/kustomization.yaml" ]; then
    # As in deploy_services.sh: hand the CLI back its last pure render (it
    # refuses files the air-gap patch changed or added).
    RENDER_REF="refs/airgap/${NAME}/render"
    if git -C "${GITOPS_DIR}" rev-parse -q --verify "${RENDER_REF}" >/dev/null 2>&1; then
        git -C "${GITOPS_DIR}" diff --name-only "${RENDER_REF}" -- "applications/overlays/${NAME}" | while read -r f; do
            if git -C "${GITOPS_DIR}" cat-file -e "${RENDER_REF}:${f}" 2>/dev/null; then
                git -C "${GITOPS_DIR}" checkout -q "${RENDER_REF}" -- "${f}"
            else rm -f "${GITOPS_DIR}/${f}"; fi
        done
    fi
    MARK=$(mktemp); sleep 1
    run_logged render opencenter --yes cluster generate "${CLUSTER}" --render-only --force
    find "${GITOPS_DIR}" -path "${GITOPS_DIR}/.git" -prune -o -name '*.bak-*' -newer "${MARK}" -type f -print \
        | xargs -r rm -f; rm -f "${MARK}"
else
    run_logged render opencenter --yes cluster generate "${CLUSTER}" --render-only
fi
# The render leaves credential Secrets in plaintext until secrets sync.
run_logged secrets-sync opencenter --yes secrets sync "${CLUSTER}" --force
run_logged validate opencenter cluster validate "${CLUSTER}"
VIP=$(cfg opencenter.infrastructure.networking.vrrp_ip)
[ -n "${VIP}" ] || die "opencenter.infrastructure.networking.vrrp_ip (API VIP) is not set"

# ---- 2. Kubespray inventory via gitops-base's module (OpenTofu, offline) ----
TF_DIR="${INSTALL_PATH}/kubespray/tofu/${NAME}"
INV="${INSTALL_PATH}/kubespray/inventory/${NAME}"
rm -rf "${INV}"; mkdir -p "${TF_DIR}" "${INV}"
"${PY}" "${SCRIPTS}/render_kubespray_inventory.py" --cli-main-tf "${CLI_TF}" \
    --module-dir "${ASSETS}/kubespray-module" --nodes "${NODES}" --vip "${VIP}" --ssh-key "${SSH_KEY}" --out "${TF_DIR}"
cp "${ASSETS}/.terraform.lock.hcl" "${TF_DIR}/.terraform.lock.hcl"
cat > "${TF_DIR}/tofurc" <<EOF
provider_installation {
  filesystem_mirror {
    path    = "${ASSETS}/tofu-mirror"
    include = ["*/*/*"]
  }
  direct { exclude = ["*/*/*"] }
}
EOF
export TF_CLI_CONFIG_FILE="${TF_DIR}/tofurc"
(cd "${TF_DIR}" && run_logged tofu-init tofu init -input=false)
(cd "${TF_DIR}" && run_logged tofu-apply tofu apply -auto-approve -input=false \
    -var=opencenter_lifecycle_mode=cli "-var=inventory_output_dir=${INV}")
API_ADDR=$(cd "${TF_DIR}" && tofu output -raw k8s_api_address)
API_PORT=$(cd "${TF_DIR}" && tofu output -raw k8s_api_port)
INVENTORY="${INV}/inventory.yaml"
[ -f "${INVENTORY}" ] || die "module did not render ${INVENTORY}"
log "inventory ${INVENTORY}; API https://${API_ADDR}:${API_PORT}"

# ---- 3. air-gap group_vars ---------------------------------------------------
mkdir -p "${INV}/group_vars/all" "${INV}/group_vars/k8s_cluster"
"${PY}" "${SCRIPTS}/generate_offline_yml.py" --bastion-ip "${BASTION_IP}" --output "${INV}/group_vars/all/offline.yml" >/dev/null
# containerd mirrors for every registry the bundled images come from (not only
# kubespray-offline's five), so nodes pull upstream references from the
# bastion registry without any in-cluster image rewriting.
"${PY}" - "${INV}/group_vars/all/offline.yml" "${LOCK}" <<'EOF'
import json, sys, yaml
path, lock = sys.argv[1], json.load(open(sys.argv[2]))
doc = yaml.safe_load(open(path))
mirrors = doc["containerd_registries_mirrors"]
have = {m["prefix"] for m in mirrors}
template = next(m for m in mirrors if m["prefix"] == "docker.io")["mirrors"]
for host in sorted({i.split("/", 1)[0] for i in lock["images"]} - have):
    mirrors.append({"prefix": host, "mirrors": template})
yaml.safe_dump(doc, open(path, "w"), sort_keys=False)
EOF
FQDN=$(cfg opencenter.cluster.cluster_fqdn)
DOMAINS=("${FQDN}")
[ -s "${INSTALL_PATH}/data/endpoints/endpoints.list" ] && mapfile -t -O 1 DOMAINS < "${INSTALL_PATH}/data/endpoints/endpoints.list"
"${PY}" - "${INV}/group_vars/k8s_cluster/airgap-site-dns.yml" "${BASTION_IP}" "${DOMAINS[@]}" <<'EOF'
import sys, yaml
out, dns, domains = sys.argv[1], sys.argv[2], sys.argv[3:]
zones = [{"zones": domains, "nameservers": [dns], "cache": 30}]
yaml.safe_dump({
    "coredns_external_zones": zones,
    "nodelocaldns_external_zones": zones,
    # nodelocaldns forwards "." here; the node resolvers would loop back to it.
    "upstream_dns_servers": [dns],
}, open(out, "w"), sort_keys=False)
EOF

# ---- 4/5. Ansible: node prep, offline repos, OS hardening, Kubespray --------
kubespray_dir() { ls -d "${INSTALL_PATH}"/offline/kubespray-*/ 2>/dev/null | head -1 || true; }
KUBESPRAY_DIR=$(kubespray_dir)
if [ -z "${KUBESPRAY_DIR}" ]; then
    run_logged extract bash "${INSTALL_PATH}/offline/extract-kubespray.sh"
    KUBESPRAY_DIR=$(kubespray_dir)
    [ -n "${KUBESPRAY_DIR}" ] || die "Kubespray not extracted under ${INSTALL_PATH}/offline"
fi
# Kubespray's own Ansible (its requirements.txt) from the bastion's offline
# PyPI index, as openCenter-cli's kubespray-prepare does online.
VENV="${HOME}/.venv/kubespray"
if [ ! -x "${VENV}/bin/ansible-playbook" ]; then
    run_logged venv python3 -m venv "${VENV}"
    run_logged pip "${VENV}/bin/pip" install -q -r "${KUBESPRAY_DIR}/requirements.txt"
fi
export PATH="${VENV}/bin:${PATH}" ANSIBLE_HOST_KEY_CHECKING=False
AP=(ansible-playbook -i "${INVENTORY}" -f 10)
DNS_JSON=$(printf '%s\n' "${DOMAINS[@]}" | "${PY}" -c 'import json,sys; print(json.dumps([l.strip() for l in sys.stdin if l.strip()]))')
run_logged node-prep "${AP[@]}" "${SCRIPTS}/playbooks/node-prep.yml" \
    -e "{\"airgap_site_dns\": \"${BASTION_IP}\", \"airgap_site_dns_domains\": ${DNS_JSON}}"
run_logged offline-repo "${AP[@]}" "${INSTALL_PATH}/offline/playbook/offline-repo.yml" --become
# offline-repo refreshes apt only when it changes the repo file; a new bundle
# can add packages to the same repo (e.g. OS hardening), so always refresh.
run_logged apt-update ansible k8s_cluster -i "${INVENTORY}" -f 10 -b -m ansible.builtin.apt -a update_cache=yes
if [ "$(cfg opencenter.infrastructure.networking.security.os_hardening)" = "true" ]; then
    # Same playbook openCenter-cli writes (kubespray_lifecycle.go), bundled role.
    printf -- '- name: Harden all OS Systems\n  hosts: k8s_cluster\n  become: yes\n  roles:\n    - ansible-hardening\n' \
        > "${INV}/os_hardening_playbook.yml"
    ANSIBLE_ROLES_PATH="${ASSETS}" run_logged os-hardening "${AP[@]}" "${INV}/os_hardening_playbook.yml" -b --become-user=root
fi
HARDEN=()
[ -f "${INV}/k8s_hardening.yml" ] && [ "$(cfg opencenter.cluster.kubernetes.security.k8s_hardening)" = "true" ] \
    && HARDEN=(-e "@${INV}/k8s_hardening.yml")
# Like openCenter-cli's resumable kubespray-deploy step: skip once every node
# is registered. With network_plugin none, a re-run of cluster.yml waits for
# control planes to be Ready, which needs the CNI installed after it.
KUBECONFIG_OUT="${HOME}/.config/opencenter/clusters/secrets/${ORG}/${NAME}/kubernetes/kubeconfig.yaml"
WANT=$("${PY}" -c 'import sys,yaml; d=yaml.safe_load(open(sys.argv[1])); print(len(d.get("control_plane") or [])+len(d.get("workers") or []))' "${NODES}")
HAVE=$(KUBECONFIG="${KUBECONFIG_OUT}" kubectl get nodes --no-headers 2>/dev/null | wc -l || true)
if [ "${RERUN_KUBESPRAY}" = false ] && [ "${HAVE}" -ge "${WANT}" ]; then
    log "Kubernetes already deployed (${HAVE} nodes); skipping cluster.yml (--rerun-kubespray to force)"
    # Registry mirrors may change with a new bundle: reapply containerd config.
    (cd "${KUBESPRAY_DIR}" && ANSIBLE_ROLES_PATH="${KUBESPRAY_DIR}/roles" \
        run_logged containerd "${AP[@]}" cluster.yml -b --become-user=root --tags containerd "${HARDEN[@]}")
else
    (cd "${KUBESPRAY_DIR}" && ANSIBLE_ROLES_PATH="${KUBESPRAY_DIR}/roles" \
        run_logged kubespray "${AP[@]}" cluster.yml -b --become-user=root "${HARDEN[@]}")
fi

# The bastion package intentionally does not carry a second Kubernetes client
# binary. Kubespray installs the cluster-matched kubectl on every control plane;
# fetch that exact version before the local kubeconfig and Calico steps use it.
if ! command -v kubectl >/dev/null 2>&1; then
    TMP_KUBECTL=$(mktemp)
    ansible 'kube_control_plane[0]' -i "${INVENTORY}" -b -m fetch \
        -a "src=/usr/local/bin/kubectl dest=${TMP_KUBECTL} flat=true" >/dev/null \
        || { rm -f "${TMP_KUBECTL}"; die "could not fetch kubectl from the first control plane"; }
    install -m 0755 "${TMP_KUBECTL}" "${INSTALL_PATH}/bin/kubectl"
    rm -f "${TMP_KUBECTL}"
    log "installed cluster-matched kubectl on the bastion"
fi

# ---- 6. kubeconfig -> API VIP ------------------------------------------------
mkdir -p "$(dirname "${KUBECONFIG_OUT}")" "${HOME}/.kube"
TMPK=$(mktemp)
ansible 'kube_control_plane[0]' -i "${INVENTORY}" -b -m fetch \
    -a "src=/etc/kubernetes/admin.conf dest=${TMPK} flat=true" >/dev/null
sed -E "s#server: https://[^ ]+#server: https://${API_ADDR}:${API_PORT}#" "${TMPK}" > "${KUBECONFIG_OUT}"
chmod 600 "${KUBECONFIG_OUT}"; rm -f "${TMPK}"
install -m 600 "${KUBECONFIG_OUT}" "${HOME}/.kube/config"
export KUBECONFIG="${KUBECONFIG_OUT}"
kubectl get --raw /readyz >/dev/null || die "API not reachable at https://${API_ADDR}:${API_PORT}"
log "kubeconfig ${KUBECONFIG_OUT} (https://${API_ADDR}:${API_PORT})"

# ---- 7. Calico (openCenter-cli installOpenStackCalicoWithHelm) -------------
CHART="${ASSETS}/$("${PY}" -c 'import json,sys; print(json.load(open(sys.argv[1]))["cluster_assets"]["calico"]["chart"])' "${LOCK}")"
if [ "$(kubectl get tigerastatus/calico -o jsonpath="{.status.conditions[?(@.type=='Available')].status}" 2>/dev/null)" != "True" ]; then
    run_logged calico-crds kubectl apply --server-side -f "${ASSETS}/calico/operator-crds.yaml"
    run_logged calico-crds-wait kubectl wait --for=condition=established --timeout=60s \
        crd/installations.operator.tigera.io crd/apiservers.operator.tigera.io \
        crd/goldmanes.operator.tigera.io crd/whiskers.operator.tigera.io
    # Same as openCenter-cli (Helm 4, server-side apply): --force-conflicts lets
    # a re-run reconcile fields the Tigera operator has since taken over.
    helm version --short | grep -q '^v4' || die "Helm 4 required (openCenter-cli); found $(helm version --short)"
    run_logged calico-helm helm upgrade --install calico "${CHART}" --namespace tigera-operator \
        --create-namespace --skip-crds --force-conflicts -f "${CALICO_VALUES}"
fi
run_logged calico-operator kubectl -n tigera-operator rollout status deployment/tigera-operator --timeout=5m
run_logged calico-create kubectl wait --for=create tigerastatus/calico --timeout=5m
run_logged calico-available kubectl wait --for=condition=Available tigerastatus/calico --timeout=10m
run_logged calico-pods kubectl -n calico-system wait --for=condition=Ready pods --all --timeout=10m

# ---- 8. CoreDNS toleration (openCenter-cli patch-coredns-toleration) -------
kubectl -n kube-system patch deployment coredns --type=strategic -p \
    '{"spec":{"template":{"spec":{"tolerations":[{"key":"node.cloudprovider.kubernetes.io/uninitialized","operator":"Exists","effect":"NoSchedule"}]}}}}' >/dev/null
log "cluster ready for deploy_services.sh: $(kubectl get nodes --no-headers | wc -l) nodes"
