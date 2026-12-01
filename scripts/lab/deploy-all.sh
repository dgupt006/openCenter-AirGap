#!/bin/bash
# Offline deployment on the bastion from the bundle: bastion package, site DNS
# and Git repo, mirror, Kubernetes (deploy_cluster.sh), services
# (deploy_services.sh). Runs detached on the bastion (survives ssh drops) and
# follows its progress.
# Usage: scripts/lab/deploy-all.sh [--offline]   (--offline: block the deploying
#        user's internet except the air-gap subnet for the whole run, to prove it)
#        scripts/lab/deploy-all.sh --follow       (re-attach to a running deploy)
set -euo pipefail; source "$(dirname "$0")/lab.env"; [ -z "${LAB_ENV:-}" ] || source "${LAB_ENV}"
CLUSTER_NAME=${CLUSTER##*/}
MODE=${1:-}
if [ "$MODE" != --follow ]; then
  E=""; for h in $ENDPOINTS; do E="$E --endpoint $h.api.dfw3.rackspacecloud.com"; done
  on_bastion <<EOF
pgrep -f "[l]ab-deploy-run" >/dev/null && { echo "a deploy is already running"; exit 1; }
[ -r "$SITE_DIR/site.yaml" ] || { echo "missing $SITE_DIR/site.yaml"; exit 1; }
grep -q "openstack.network_id: $NETWORK\$" "$SITE_DIR/site.yaml" || {
  echo "site.yaml network_id does not match lab network $NETWORK"; exit 1;
}
grep -q "openstack.subnet_id: $SUBNET\$" "$SITE_DIR/site.yaml" || {
  echo "site.yaml subnet_id does not match lab subnet $SUBNET"; exit 1;
}
cat > /tmp/lab-deploy-run.sh <<'RUN'
#!/bin/bash
set -euo pipefail
step() { echo "=== \$(date +%H:%M:%S) \$*"; }
if [ "$MODE" = --offline ]; then
  U=\$(id -u); sudo iptables -N AIRGAP-EGRESS 2>/dev/null || sudo iptables -F AIRGAP-EGRESS
  for r in "-o lo" "-d 10.253.0.0/24" "-m conntrack --ctstate ESTABLISHED,RELATED"; do sudo iptables -A AIRGAP-EGRESS \$r -j RETURN; done
  sudo iptables -A AIRGAP-EGRESS -j REJECT
  sudo iptables -C OUTPUT -m owner --uid-owner \$U -j AIRGAP-EGRESS 2>/dev/null || sudo iptables -I OUTPUT 1 -m owner --uid-owner \$U -j AIRGAP-EGRESS
  trap 'sudo iptables -D OUTPUT -m owner --uid-owner \$U -j AIRGAP-EGRESS; sudo iptables -F AIRGAP-EGRESS; sudo iptables -X AIRGAP-EGRESS' EXIT
  step "offline: github \$(curl -s -m 5 -o /dev/null https://github.com && echo REACHABLE || echo blocked)"
fi
cd $DIST && sha256sum --quiet -c SHA256SUMS
if [ -e /opt/opencenter/.disposable-bootstrap-complete ]; then
  step "1/5 bastion package already bootstrapped"
else
  step "1/5 bastion package"; ./zarf package deploy zarf-package-opencenter-airgap-bastion-amd64-main.tar.zst --confirm --set-variables BASTION_IP=$BASTION_IP > /tmp/lab-bastion.log 2>&1
fi
step "2/5 site DNS + GitOps repo"
sudo install -d -o "\$(id -u)" -g "\$(id -g)" /opt/opencenter/data/endpoints
/opt/opencenter/scripts/bastion/start-endpoints.sh --bastion-ip $BASTION_IP --cluster-domain $CLUSTER_FQDN $E | grep "site DNS"
BASTION_IP=$BASTION_IP /opt/opencenter/scripts/bastion/create-gitops-repo.sh ${CLUSTER_NAME}-gitops | grep ready
step "3/5 mirror bundle";    /opt/opencenter/scripts/deploy_services.sh --mirror-only --bundle $DIST --cluster $CLUSTER --bastion-ip $BASTION_IP | tail -1
step "4/5 Kubernetes";       /opt/opencenter/scripts/deploy_cluster.sh --cluster $CLUSTER --bastion-ip $BASTION_IP --nodes $SITE_DIR/nodes.yaml --site $SITE_DIR/site.yaml | tail -1
step "5/5 services";         /opt/opencenter/scripts/deploy_services.sh --cluster $CLUSTER --bastion-ip $BASTION_IP --site $SITE_DIR/site.yaml --timeout 60 | grep -E "all Flux|Kustomizations,|not Ready after|site DNS"
step "DONE"
RUN
chmod +x /tmp/lab-deploy-run.sh
cd ~ && nohup /tmp/lab-deploy-run.sh > /tmp/lab-deploy.log 2>&1 < /dev/null & disown
echo started
EOF
fi
log "following /tmp/lab-deploy.log on the bastion (Ctrl+C stops following, not the deploy)"
bastion_ssh 'tail -n +1 -f /tmp/lab-deploy.log & T=$!; while pgrep -f "[l]ab-deploy-run" >/dev/null; do sleep 15; done; sleep 2; kill $T'
bastion_ssh 'grep -q "^=== .* DONE" /tmp/lab-deploy.log' || die "deploy did not finish; see /tmp/lab-deploy.log and the step logs /tmp/deploy-*.log on the bastion"
log "deploy finished; run scripts/lab/verify.sh"
