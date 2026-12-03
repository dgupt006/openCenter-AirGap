#!/bin/bash
# DESTROY the lab cluster: rebuild the node VMs, delete what Kubernetes created
# in OpenStack (LBs, Cinder volumes), the S3 buckets and keys, reset the
# bastion runtime, and re-authorize the deploy key on the rebuilt nodes.
# Keeps: the builder, cluster config, credentials, VIP port (see runbook step 0).
# Usage: scripts/lab/teardown.sh --yes
set -euo pipefail; source "$(dirname "$0")/lab.env"; [ -z "${LAB_ENV:-}" ] || source "${LAB_ENV}"
[ "${1:-}" = --yes ] || die "irreversible: re-run with --yes"
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT

log "recording cluster volumes and load balancers"
ssh "$BASTION" 'export KUBECONFIG=~/.config/opencenter/clusters/secrets/airgap/airgap-dfw3/kubernetes/kubeconfig.yaml
  timeout 60 kubectl get pv -o jsonpath="{range .items[*]}{.spec.csi.volumeHandle}{\"\n\"}{end}" 2>/dev/null || true' > "$W/vols"
ssh "$BASTION" 'export KUBECONFIG=~/.config/opencenter/clusters/secrets/airgap/airgap-dfw3/kubernetes/kubeconfig.yaml
  timeout 60 kubectl get svc -A -o jsonpath="{range .items[?(@.spec.type==\"LoadBalancer\")]}{.metadata.annotations.loadbalancer\.openstack\.org/load-balancer-id}{\"\n\"}{end}" 2>/dev/null || true' > "$W/lbs"
log "$(grep -c . "$W/vols" || true) volumes, $(grep -c . "$W/lbs" || true) load balancers"

log "rebuilding node VMs"
for n in $NODES; do os server rebuild --image "$IMAGE" "$SERVER_PREFIX$n$SERVER_SUFFIX" >/dev/null & done; wait
for lb in $(cat "$W/lbs"); do os loadbalancer delete --cascade "$lb" || true; done
for try in 1 2 3 4 5 6 7 8; do   # wait for rebuilds, detach, then delete volumes
  sleep 30; left=0
  for v in $(cat "$W/vols"); do
    st=$(os volume show "$v" -f value -c status 2>/dev/null) || continue; left=$((left+1))
    if [ "$st" = in-use ]; then
      for s in $(os volume show "$v" -f json -c attachments | python3 -c "import json,sys; [print(a['server_id']) for a in json.load(sys.stdin)['attachments']]"); do
        os server remove volume "$s" "$v" 2>/dev/null || true; done
    else os volume delete "$v" 2>/dev/null || true; fi
  done
  [ $left = 0 ] && break
done
for n in $NODES; do  # a hypervisor libvirtError leaves a server in ERROR: rebuild again
  s=$SERVER_PREFIX$n$SERVER_SUFFIX
  [ "$(os server show "$s" -f value -c status)" = ERROR ] && os server rebuild --image "$IMAGE" --wait "$s" >/dev/null
done
log "volumes left: $(for v in $(cat "$W/vols"); do os volume show "$v" >/dev/null 2>&1 && echo x; done | wc -l | tr -d ' ')"

log "deleting buckets and S3 keys"
for b in $(os container list -f value | grep -E "^airgap-dfw3-($(echo $STORAGE_SERVICES | tr ' ' '|'))$" || true); do os container delete --recursive "$b"; done
LIVE=$(os ec2 credentials list -f value -c Access)
for k in $(grep -oE '[0-9a-f]{32}' "$OPS_DIR/clusters/blueprints/airgap/airgap-dfw3/airgap-dfw3-config.yaml" | sort -u); do
  echo "$LIVE" | grep -qx "$k" && os ec2 credentials delete "$k"; done

log "resetting bastion runtime"
on_bastion <<'EOF'
for c in registry nginx endpoint-forwarder site-dns gitea; do sudo /usr/local/bin/nerdctl rm -f $c >/dev/null 2>&1 || true; done
sudo find /opt/opencenter/data/registry /opt/opencenter/data/gitea /opt/opencenter/data/endpoints -mindepth 1 -delete
cd /opt/opencenter && sudo rm -rf bin scripts services cluster-assets offline target-scripts playbook repos \
  k8s-binaries python-wheels python-wheels-flat packages venv kubespray bastion-images zarf logs secrets/gitea
rm -rf ~/.config/opencenter/clusters/gitops/airgap ~/.config/opencenter/clusters/secrets/airgap/airgap-dfw3/kubernetes ~/.kube ~/.venv
EOF

log "authorizing the deploy key on the rebuilt nodes"
on_bastion -A <<'EOF'
P=$(cat ~/.ssh/airgap_deploy.pub)
for ip in 11 12 13 14 15 16; do h=10.253.0.$ip; ssh-keygen -R $h >/dev/null 2>&1
  for t in 1 2 3 4 5 6 7 8 9 10; do
    ssh -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 ubuntu@$h \
      "grep -qF \"$P\" ~/.ssh/authorized_keys || echo \"$P\" >> ~/.ssh/authorized_keys" 2>/dev/null && break; sleep 20; done
  ssh -o BatchMode=yes -o IdentitiesOnly=yes -i ~/.ssh/airgap_deploy ubuntu@$h true || { echo "node $h not reachable"; exit 1; }
done
echo "deploy key on 6/6 nodes"
EOF
log "done"
