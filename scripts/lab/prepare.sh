#!/bin/bash
# Connected-side preparation: fresh buckets and per-service S3 keys (openCenter-cli),
# cluster config to the bastion, VIP port + allowed-address-pairs, site files.
# Usage: scripts/lab/prepare.sh
set -euo pipefail; source "$(dirname "$0")/lab.env"; [ -z "${LAB_ENV:-}" ] || source "${LAB_ENV}"
for s in $STORAGE_SERVICES; do
  for try in 1 2 3; do   # Swift occasionally resets the connection
    $OC --config-dir "$OPS_DIR" --yes cluster service storage apply "$s" --cluster "$CLUSTER" --backend s3 \
      --s3-endpoint "$S3_ENDPOINT" --os-cloud "$OS_CLOUD" --rotate-credentials > /tmp/lab-storage-$s.log 2>&1 && break
    [ $try = 3 ] && { tail -3 /tmp/lab-storage-$s.log; die "storage $s failed"; }; sleep 10
  done; log "storage $s ok"
done
[ "$(os container list -f value | grep -c '^airgap-dfw3-')" -ge 5 ] || die "expected 5 buckets"
scp -q "$OPS_DIR/clusters/blueprints/airgap/airgap-dfw3/airgap-dfw3-config.yaml" "$BASTION:$CONFIG_REL"
ssh "$BASTION" "chmod 600 $CONFIG_REL"
ARGS=(); for n in $NODES; do ARGS+=(--${n:0:2}); ARGS+=("$SERVER_PREFIX$n$SERVER_SUFFIX"); done
ARGS=("${ARGS[@]//--cp/--control-plane}"); ARGS=("${ARGS[@]//--wn/--worker}")
"$REPO_DIR/scripts/deploy/openstack/prepare_preprovisioned_ports.sh" --os-cloud "$OS_CLOUD" --network "$NETWORK" \
  --subnet "$SUBNET" --vip "$VIP" --subnet-nodes 10.253.0.0/24 --subnet-pods 10.42.0.0/16 \
  --subnet-services 10.43.0.0/16 --name-prefix airgap-dfw3- "${ARGS[@]}" | tail -1
scp -q "$REPO_DIR/examples/airgap-dfw3/site.yaml" "$REPO_DIR/examples/airgap-dfw3/nodes.yaml" "$BASTION:/tmp/"
on_bastion <<EOF
mkdir -p $SITE_DIR && install -m 644 /tmp/site.yaml /tmp/nodes.yaml $SITE_DIR/
EOF
log "ready to deploy"
