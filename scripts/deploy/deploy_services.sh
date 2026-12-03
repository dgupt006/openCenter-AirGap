#!/bin/bash
# Deploy the openCenter platform services on an air-gapped cluster (phase 3).
#
# Runs on the bastion after the bastion and services Zarf packages are deployed
# and `zarf init` points at the bastion registry and Git server. Everything is
# offline: openCenter-cli renders the cluster overlay, airgap_gitops.py points
# its sources at the bastion, and Flux pulls from the bastion Git server.
#
#   1. apply site values (site_config.py) and validate the cluster config
#   2. openCenter-cli: cluster generate --render-only, secrets sync
#   3. Flux sync manifests for an SSH deploy key (flux-system/)
#   4. airgap_gitops.py (Helm sources -> bastion OCI, cluster repo, OLM pins)
#   5. commit and push the overlay to the bastion Git server
#   6. cluster: Flux controllers, flux-system / sops-age / Zarf git secrets,
#      Flux sync objects
#   7. approve pinned OLM InstallPlans, wait for Kustomizations/HelmReleases
#
# openCenter-cli rc08 bootstraps Flux only with token auth through a provider
# API; here Flux uses an SSH deploy key, and the Zarf agent must not touch the
# cluster-repo GitRepository (it would replace its secretRef), so the sync
# objects are written here instead of `flux bootstrap`.
#
# Usage: deploy_services.sh --cluster <org>/<name> --bastion-ip <ip> [--site <site.yaml>]
#                           [--registry <host:port>] [--timeout <minutes>] [--skip-wait]
#                           [--private-ca-issuer <ClusterIssuer>|none]   (default rackspace-ca)
#                           [--bundle <bundle dir>]   (zarf init, services package, charts first)
# Idempotent: rerun after changing the site file or the cluster config.
set -euo pipefail

INSTALL_PATH="${INSTALL_PATH:-/opt/opencenter}"
PY="${INSTALL_PATH}/venv/bin/python"
SCRIPTS="${INSTALL_PATH}/scripts"
LOCK="${INSTALL_PATH}/services/services.lock.json"
export PATH="${INSTALL_PATH}/bin:${PATH}"
TOLERATION="node.cloudprovider.kubernetes.io/uninitialized"   # as openCenter-cli's bootstrap

CLUSTER="" BASTION_IP="" SITE="" REGISTRY="" TIMEOUT_MIN=60 SKIP_WAIT=false BUNDLE="" MIRROR_ONLY=false
# Service certificates come from a private CA in the air gap (no public ACME);
# openCenter-cli rc08 defaults to the self-signed "rackspace-ca" ClusterIssuer.
PRIVATE_CA_ISSUER="rackspace-ca"
while [ $# -gt 0 ]; do
    case "$1" in
        --cluster) CLUSTER="$2"; shift 2 ;;
        --bastion-ip) BASTION_IP="$2"; shift 2 ;;
        --site) SITE="$2"; shift 2 ;;
        --registry) REGISTRY="$2"; shift 2 ;;
        --timeout) TIMEOUT_MIN="$2"; shift 2 ;;
        --private-ca-issuer) PRIVATE_CA_ISSUER="$2"; shift 2 ;;
        --bundle) BUNDLE="$2"; shift 2 ;;
        --mirror-only) MIRROR_ONLY=true; shift ;;
        --skip-wait) SKIP_WAIT=true; shift ;;
        -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done
[ -n "${CLUSTER}" ] && [ -n "${BASTION_IP}" ] || { echo "--cluster and --bastion-ip are required" >&2; exit 2; }
case "${CLUSTER}" in */*) ;; *) echo "--cluster must be <org>/<name>" >&2; exit 2 ;; esac
ORG="${CLUSTER%%/*}" NAME="${CLUSTER##*/}"
REGISTRY="${REGISTRY:-${BASTION_IP}:35000}"
CONFIG="${HOME}/.config/opencenter/clusters/blueprints/${ORG}/${NAME}/${NAME}-config.yaml"

log() { echo "[deploy-services] $*"; }
die() { echo "[deploy-services] ERROR: $*" >&2; exit 1; }
[ -f "${CONFIG}" ] || die "cluster config ${CONFIG} not found (opencenter cluster init first)"
[ -f "${LOCK}" ] || die "${LOCK} not found (deploy the bastion package first)"
run_logged() {  # run a command quietly; show its log tail on failure
    local logf="/tmp/deploy-services-$1.log"; shift
    "$@" >"${logf}" 2>&1 || { grep -v "INFO repaired" "${logf}" | tail -30; die "$* failed (log ${logf})"; }
}
for tool in opencenter git sops helm; do command -v "${tool}" >/dev/null || die "${tool} not on PATH"; done

# ---- 0. bundle: Zarf init + services package + charts ----------------------
if [ -n "${BUNDLE}" ]; then
    BUNDLE=$(cd "${BUNDLE}" && pwd)
    log "verifying bundle ${BUNDLE}"
    (cd "${BUNDLE}" && sha256sum --quiet -c SHA256SUMS) || die "bundle checksum verification failed"
    # Zarf expands the services package before pushing it.  Keep that workspace
    # beside the bundle (normally the bastion data volume), not on a small root
    # filesystem's /tmp.
    export TMPDIR="${TMPDIR:-${BUNDLE}/.zarf-tmp}"
    mkdir -p "${TMPDIR}"
    REGISTRY_AVAIL_KIB=$(df -Pk /var/lib/registry | awk 'NR == 2 {print $4}')
    [ "${REGISTRY_AVAIL_KIB}" -ge $((25 * 1024 * 1024)) ] \
        || die "/var/lib/registry needs at least 25 GiB free; mount it on the bastion data volume before mirroring"
    ZARF="${BUNDLE}/zarf"
    SERVICES_PKG=$("${PY}" -c 'import json,sys; print(json.load(open(sys.argv[1]))["packages"]["services"])' \
        "${BUNDLE}/bundle.json")
    # Zarf as packaging/transport only (no `zarf init`, no in-cluster agent):
    # push the images to the bastion registry under their upstream paths and
    # tags (--no-img-checksum), which the nodes' containerd mirrors resolve,
    # and gitops-base to the bastion Git server.
    log "mirroring ${SERVICES_PKG} (images -> ${REGISTRY}, repos -> Gitea)"
    run_logged zarf-mirror "${ZARF}" package mirror-resources "${BUNDLE}/${SERVICES_PKG}" --confirm \
        --plain-http --no-img-checksum --registry-url "${REGISTRY}" \
        --git-url "http://${BASTION_IP}:3000" --git-push-username zarf-git-user \
        --git-push-password "$(cat "${INSTALL_PATH}/secrets/gitea/zarf-git-user.pw")"
    log "pushing charts to oci://${REGISTRY}/charts"
    "${PY}" - "${LOCK}" "${INSTALL_PATH}/services/charts" <<'EOF' | while read -r tgz repo; do
import json, sys
for c in json.load(open(sys.argv[1]))["charts"]:
    print(f"{sys.argv[2]}/{c['file']} {c['oci_repository']}")
EOF
        helm push "${tgz}" "oci://${REGISTRY}/${repo}" --plain-http >/dev/null 2>&1 \
            || die "helm push ${tgz} failed"
    done
fi
# Before deploy_cluster.sh: Calico's images must be in the registry first.
if [ "${MIRROR_ONLY}" = true ]; then log "bundle content mirrored to the bastion"; exit 0; fi
for tool in flux kubectl; do command -v "${tool}" >/dev/null || die "${tool} not on PATH"; done

# ---- 1. site values + validation -------------------------------------------
if [ -n "${SITE}" ]; then
    log "applying site values from ${SITE}"
    "${PY}" "${SCRIPTS}/site_config.py" --config "${CONFIG}" --site "${SITE}"
fi
log "validating ${CLUSTER}"
opencenter cluster validate "${CLUSTER}" >/tmp/deploy-services-validate.log 2>&1 \
    || { tail -30 /tmp/deploy-services-validate.log; die "cluster validation failed"; }

cfg() {  # read a dotted path from the cluster config
    "${PY}" - "${CONFIG}" "$1" <<'EOF'
import sys, yaml
v = yaml.safe_load(open(sys.argv[1]))
for k in sys.argv[2].split("."):
    v = (v or {}).get(k)
print("" if v is None else v)
EOF
}
REPO_URL=$(cfg opencenter.gitops.repository.url)
BRANCH=$(cfg opencenter.gitops.repository.branch); BRANCH="${BRANCH:-main}"
REPO_DIR=$(cfg opencenter.gitops.repository.local_dir)
SSH_KEY=$(cfg opencenter.gitops.auth.ssh.private_key)
AGE_KEY=$(cfg secrets.sops_age_key_file)
case "${REPO_URL}" in ssh://*) ;; *) die "gitops.repository.url must be ssh:// (bastion Git server deploy key); got ${REPO_URL}" ;; esac
[ -s "${SSH_KEY}" ] || die "deploy key ${SSH_KEY} missing (scripts/bastion/create-gitops-repo.sh)"
[ -s "${AGE_KEY}" ] || die "SOPS age key ${AGE_KEY} missing"
OVERLAY_REL="applications/overlays/${NAME}"
OVERLAY="${REPO_DIR}/${OVERLAY_REL}"
KNOWN_HOSTS="$(dirname "${SSH_KEY}")/known_hosts"
export GIT_SSH_COMMAND="ssh -i ${SSH_KEY} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=${KNOWN_HOSTS}"
GIT="git -C ${REPO_DIR} -c user.name=openCenter-airgap -c user.email=airgap@opencenter.local"

commit() {  # commit everything staged-able; the repo's pre-commit hook scans for plaintext secrets
    ${GIT} add -A
    if ${GIT} diff --cached --quiet; then log "no changes for: $1"; else ${GIT} commit -qm "$1"; log "committed: $1"; fi
}

# ---- 2. openCenter-cli render ------------------------------------------------
log "rendering ${CLUSTER} with openCenter-cli $(opencenter version 2>/dev/null | awk '/version/ {print $3; exit}')"
RENDER_REF="refs/airgap/${NAME}/render"   # last commit holding pure CLI output
if ${GIT} rev-parse -q --verify "${RENDER_REF}" >/dev/null; then
    # The CLI records ownership hashes of what it generated and refuses to
    # overwrite changed files, so hand it back its own output before
    # re-rendering; the air-gap patch is re-applied below.
    # Files added after the render (by airgap_gitops.py) are removed too: the
    # CLI refuses "user-authored files" in paths it owns. Steps 3-4 recreate them.
    ${GIT} diff --name-only "${RENDER_REF}" -- "${OVERLAY_REL}" | while read -r f; do
        if ${GIT} cat-file -e "${RENDER_REF}:${f}" 2>/dev/null; then ${GIT} checkout -q "${RENDER_REF}" -- "${f}"
        else rm -f "${REPO_DIR}/${f}"; fi
    done
fi
if [ -f "${OVERLAY}/kustomization.yaml" ]; then
    # rc08 re-renders only with --force, which copies every overlay file to
    # <file>.bak-<timestamp>. Git already holds the previous render, so the
    # copies from this run are removed.
    MARK=$(mktemp); sleep 1
    run_logged generate opencenter --yes cluster generate "${CLUSTER}" --render-only --force
    # Backups land in the overlay and in infrastructure/clusters/<name>.
    find "${REPO_DIR}" -path "${REPO_DIR}/.git" -prune -o -name '*.bak-*' -newer "${MARK}" -type f -print \
        | xargs -r rm -f; rm -f "${MARK}"
else
    run_logged generate opencenter --yes cluster generate "${CLUSTER}" --render-only
fi
# Credential Secrets are encrypted by `secrets sync`, not by the render; on
# the first run it takes over (--force) the plaintext files the render wrote.
run_logged secrets-sync opencenter --yes secrets sync "${CLUSTER}" --force
[ -d "${REPO_DIR}/.git" ] || git -C "${REPO_DIR}" init -q -b "${BRANCH}"
${GIT} rev-parse --verify -q HEAD >/dev/null || ${GIT} checkout -q -B "${BRANCH}"
commit "${NAME}: openCenter-cli render + secrets sync"
${GIT} update-ref "${RENDER_REF}" HEAD

# ---- 3. Flux sync manifests (SSH deploy key) -------------------------------
FLUX_DIR="${OVERLAY}/flux-system"
mkdir -p "${FLUX_DIR}"
flux install --export --toleration-keys="${TOLERATION}" > "${FLUX_DIR}/gotk-components.yaml"
{
    flux create source git flux-system --export --url="${REPO_URL}" --branch="${BRANCH}" \
        --secret-ref=flux-system --interval=1m
    flux create kustomization flux-system --export --source=GitRepository/flux-system \
        --path="./${OVERLAY_REL}" --prune=true --interval=10m
} > "${FLUX_DIR}/gotk-sync.yaml"
cat > "${FLUX_DIR}/kustomization.yaml" <<EOF
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - gotk-components.yaml
  - gotk-sync.yaml
EOF

# ---- 4. air-gap sources ------------------------------------------------------
PATCH_ARGS=()
# OpenStack without a floating network (router-less air-gap subnet): load
# balancers must be internal, which openCenter-cli rc08 cannot express.
if [ "$(cfg opencenter.infrastructure.provider)" = "openstack" ] \
        && [ -z "$(cfg opencenter.infrastructure.cloud.openstack.networking.floating_network_id)" ]; then
    PATCH_ARGS+=(--openstack-internal-lb)
fi
[ "${PRIVATE_CA_ISSUER}" = "none" ] || PATCH_ARGS+=(--private-ca-issuer "${PRIVATE_CA_ISSUER}")
PATCH_ARGS+=(--git-mirror "http://${BASTION_IP}:3000/zarf-git-user" --git-mirror-secret gitops-base-mirror)
"${PY}" "${SCRIPTS}/airgap_gitops.py" --overlay "${OVERLAY}" --lock "${LOCK}" \
    --registry "${REGISTRY}" --repo-url "${REPO_URL}" "${PATCH_ARGS[@]}" | { grep -v "^patched" || true; }
commit "${NAME}: Flux SSH sync + air-gap sources (airgap_gitops.py, flux $(flux version --client 2>/dev/null | awk '{print $2}'))"

# ---- 5. push -----------------------------------------------------------------
# gitops-base with remote kustomize resources vendored: push the bundled
# <tag>-airgap into the repository Zarf mirrored (same name Zarf derives:
# <repo>-<crc32(host/path)>), which the overlay now references.
read -r AIRGAP_TAG AIRGAP_BUNDLE MIRROR < <("${PY}" - "${LOCK}" <<'EOF'
import json, re, sys, zlib
b = json.load(open(sys.argv[1]))["gitops_base"]
if not b.get("airgap_tag"):
    print("- - -"); sys.exit()
host_path = re.sub(r"^[a-z]+://", "", b["url"]).removesuffix(".git").rstrip("/")
repo = host_path.rsplit("/", 1)[1]
print(b["airgap_tag"], b["airgap_bundle"], f"{repo}-{zlib.crc32(host_path.encode())}")
EOF
)
if [ "${AIRGAP_TAG}" != "-" ]; then
    GITEA_PW=$(cat "${INSTALL_PATH}/secrets/gitea/zarf-git-user.pw")
    TMP_REPO=$(mktemp -d)
    git init -q --bare "${TMP_REPO}"
    # Credentials via header, not the URL, so they never appear in output.
    MGIT=(git -C "${TMP_REPO}" -c credential.helper=
          -c "http.extraHeader=Authorization: Basic $(printf 'zarf-git-user:%s' "${GITEA_PW}" | base64 -w0)")
    MIRROR_URL="http://127.0.0.1:3000/zarf-git-user/${MIRROR}.git"
    # The bundle holds only the vendoring commit; its parent comes from the mirror.
    BASE_COMMIT=$("${PY}" -c 'import json,sys; print(json.load(open(sys.argv[1]))["gitops_base"]["commit"])' "${LOCK}")
    "${MGIT[@]}" fetch -q "${MIRROR_URL}" "${BASE_COMMIT}"
    "${MGIT[@]}" fetch -q "${INSTALL_PATH}/services/${AIRGAP_BUNDLE}" "refs/tags/${AIRGAP_TAG}:refs/tags/${AIRGAP_TAG}"
    "${MGIT[@]}" push -q -f "${MIRROR_URL}" "refs/tags/${AIRGAP_TAG}"
    rm -rf "${TMP_REPO}"
    curl -sf -u "zarf-git-user:${GITEA_PW}" \
        "http://127.0.0.1:3000/api/v1/repos/zarf-git-user/${MIRROR}/tags/${AIRGAP_TAG}" >/dev/null \
        || die "tag ${AIRGAP_TAG} not in mirror ${MIRROR}"
    log "gitops-base ${AIRGAP_TAG} pushed to mirror ${MIRROR}"
fi

${GIT} remote get-url airgap >/dev/null 2>&1 && ${GIT} remote set-url airgap "${REPO_URL}" || ${GIT} remote add airgap "${REPO_URL}"
${GIT} push -q airgap "HEAD:refs/heads/${BRANCH}"
log "pushed $(${GIT} rev-parse --short HEAD) to ${REPO_URL} (${BRANCH})"

# ---- 6. cluster ----------------------------------------------------------------
log "installing Flux controllers"
kubectl apply --server-side --force-conflicts -f "${FLUX_DIR}/gotk-components.yaml" >/dev/null
kubectl -n flux-system rollout status deploy --timeout=5m >/dev/null

log "creating flux-system secrets"
flux create secret git flux-system --namespace=flux-system --url="${REPO_URL}" \
    --private-key-file="${SSH_KEY}" >/dev/null
kubectl -n flux-system create secret generic sops-age --from-file=age.agekey="${AGE_KEY}" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
# gitops-base GitRepositories point at the bastion Git server mirror
# (airgap_gitops.py --git-mirror) with this read credential.
# --from-literal, not --from-file: the password file ends with a newline.
kubectl -n flux-system create secret generic gitops-base-mirror --from-literal=username=zarf-git-user \
    --from-literal=password="$(cat "${INSTALL_PATH}/secrets/gitea/zarf-git-user.pw")" --dry-run=client -o yaml \
    | kubectl apply -f - >/dev/null

log "applying Flux sync objects"
kubectl apply -f "${FLUX_DIR}/gotk-sync.yaml" >/dev/null
flux reconcile source git flux-system -n flux-system --timeout=3m >/dev/null
# Sources that `include` another GitRepository rebuild their artifact only on
# their own interval; refresh them so a changed include (e.g. the airgap ref)
# takes effect now. A fresh cluster has none yet.
for src in $(kubectl -n flux-system get gitrepositories.source.toolkit.fluxcd.io \
        -o jsonpath='{range .items[?(@.spec.include)]}{.metadata.name}{"\n"}{end}'); do
    flux reconcile source git "${src}" -n flux-system --timeout=3m >/dev/null || log "WARNING: ${src} did not reconcile"
done

# ---- 7. OLM pins + readiness -------------------------------------------------
approve_pinned_installplans() {
    # Subscriptions are pinned to Manual approval at the bundled CSV; approve
    # only InstallPlans for exactly that CSV (never an upgrade past the bundle).
    "${PY}" - "${LOCK}" <<'EOF'
import json, subprocess, sys
subs = json.load(open(sys.argv[1])).get("olm_subscriptions") or {}
for key, sub in subs.items():
    ns, csv = key.split("/")[0], sub["starting_csv"]
    out = subprocess.run(["kubectl", "get", "installplan", "-n", ns, "-o", "json"], capture_output=True, text=True)
    if out.returncode != 0:
        continue  # OLM not installed yet
    for ip in json.loads(out.stdout).get("items", []):
        if not ip["spec"].get("approved") and ip["spec"].get("clusterServiceVersionNames") == [csv]:
            name = ip["metadata"]["name"]
            print(f"[deploy-services] approving InstallPlan {ns}/{name} ({csv})", flush=True)
            subprocess.run(["kubectl", "-n", ns, "patch", "installplan", name, "--type", "merge",
                            "-p", '{"spec":{"approved":true}}'], check=True, capture_output=True)
EOF
}

update_site_dns() {
    # Bastion site DNS (stand-in for customer DNS): *.<cluster fqdn> -> the
    # Envoy Gateway load-balancer IP, once the CCM has assigned it.
    local endpoints="${SCRIPTS}/bastion/start-endpoints.sh" fqdn ip
    [ -x "${endpoints}" ] || { log "no ${endpoints}; point *.<cluster fqdn> at the Gateway IP in site DNS"; return 0; }
    fqdn=$(cfg opencenter.cluster.cluster_fqdn)
    ip=$(kubectl -n envoy-gateway-system get svc -l gateway.envoyproxy.io/owning-gateway-name \
        -o jsonpath='{.items[0].status.loadBalancer.ingress[0].ip}' 2>/dev/null || true)
    if [ -z "${ip}" ] || [ -z "${fqdn}" ]; then log "WARNING: Gateway has no load-balancer IP yet; site DNS unchanged"; return 0; fi
    "${endpoints}" --bastion-ip "${BASTION_IP}" --cluster-domain "${fqdn}" --gateway-ip "${ip}" | tail -2
    # Envoy Gateway resolved the OIDC issuers (auth.<fqdn>) before this DNS
    # change and does not retry; restart it so SecurityPolicies are re-read.
    kubectl -n envoy-gateway-system rollout restart deployment/envoy-gateway >/dev/null
    kubectl -n envoy-gateway-system rollout status deployment/envoy-gateway --timeout=5m >/dev/null
}

if [ "${SKIP_WAIT}" = true ]; then log "skipping readiness wait"; exit 0; fi
deadline=$(( $(date +%s) + TIMEOUT_MIN * 60 ))
while :; do
    approve_pinned_installplans
    not_ready=$(kubectl get kustomizations.kustomize.toolkit.fluxcd.io,helmreleases.helm.toolkit.fluxcd.io -A \
        -o jsonpath='{range .items[*]}{.kind}/{.metadata.namespace}/{.metadata.name}={.status.conditions[?(@.type=="Ready")].status}{"\n"}{end}' \
        | grep -v '=True$' || true)
    if [ -z "${not_ready}" ]; then
        log "all Flux Kustomizations and HelmReleases are Ready"
        update_site_dns
        log "$(kubectl get kustomizations.kustomize.toolkit.fluxcd.io -A --no-headers | wc -l) Kustomizations," \
            "$(kubectl get helmreleases.helm.toolkit.fluxcd.io -A --no-headers | wc -l) HelmReleases"
        exit 0
    fi
    if [ "$(date +%s)" -ge "${deadline}" ]; then
        log "not Ready after ${TIMEOUT_MIN}m:"; echo "${not_ready}" | sed 's/^/  /'
        flux get all -A --status-selector ready=false 2>/dev/null | cut -c1-220 || true
        exit 1
    fi
    log "$(echo "${not_ready}" | wc -l) not Ready yet; waiting"
    sleep 30
done
