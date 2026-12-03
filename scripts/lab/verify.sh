#!/bin/bash
# Check the deployed lab: nodes, Flux, pods, Keycloak operator, site DNS, and
# TLS (verified against the cluster CA) on every service endpoint.
# Usage: scripts/lab/verify.sh
set -euo pipefail; source "$(dirname "$0")/lab.env"; [ -z "${LAB_ENV:-}" ] || source "${LAB_ENV}"
CLUSTER_NAME=${CLUSTER##*/}
on_bastion <<EOF
export KUBECONFIG=~/.config/opencenter/clusters/secrets/airgap/${CLUSTER_NAME}/kubernetes/kubeconfig.yaml PATH=/opt/opencenter/bin:\$PATH
FAIL=0; check() { if eval "\$2"; then echo "ok    \$1"; else echo "FAIL  \$1"; FAIL=1; fi; }
check "6 nodes Ready" '[ \$(kubectl get nodes --no-headers | grep -c " Ready ") = 6 ]'
check "all Flux objects Ready (\$(kubectl get kustomizations.kustomize.toolkit.fluxcd.io -A --no-headers | wc -l) Kustomizations, \$(kubectl get helmreleases.helm.toolkit.fluxcd.io -A --no-headers | wc -l) HelmReleases)" \
  '[ -z "\$(kubectl get kustomizations.kustomize.toolkit.fluxcd.io,helmreleases.helm.toolkit.fluxcd.io -A -o jsonpath="{range .items[*]}{.status.conditions[?(@.type==\"Ready\")].status}{\"\n\"}{end}" | grep -v True)" ]'
check "all pods Running/Completed" '[ -z "\$(kubectl get pods -A --no-headers | grep -vE "Running|Completed")" ]'
check "keycloak operator Succeeded" 'kubectl -n keycloak get csv --no-headers | grep -q Succeeded'
check "no Zarf in the cluster" '! kubectl get ns zarf >/dev/null 2>&1'
GW=\$(kubectl -n envoy-gateway-system get svc -l gateway.envoyproxy.io/owning-gateway-name -o jsonpath="{.items[0].status.loadBalancer.ingress[0].ip}")
check "site DNS -> gateway \$GW" '[ "\$(dig +short @$BASTION_IP auth.$CLUSTER_FQDN)" = "\$GW" ]'
S=\$(kubectl get clusterissuer rackspace-ca -o jsonpath="{.spec.ca.secretName}")
kubectl -n cert-manager get secret \$S -o jsonpath="{.data.ca\.crt}" | base64 -d > /tmp/lab-ca.crt
for h in alertmanager auth dashboard grafana harbor prometheus; do
  c=\$(curl -s --cacert /tmp/lab-ca.crt --resolve \$h.$CLUSTER_FQDN:443:\$GW -o /dev/null -w "%{http_code}" https://\$h.$CLUSTER_FQDN/ || true)
  check "https://\$h.$CLUSTER_FQDN (\$c)" '[ "\$c" = 200 ] || [ "\$c" = 302 ]'
done
[ \$FAIL = 0 ] && echo "ALL CHECKS PASSED" || { echo "SOME CHECKS FAILED"; kubectl get pods -A --no-headers | grep -vE "Running|Completed" | head; flux get all -A --status-selector ready=false 2>/dev/null | head; exit 1; }
EOF
