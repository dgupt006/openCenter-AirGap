#!/bin/bash
# Build the bundle on the builder and wait for it; fails unless dist/ is from
# THIS run and its checksums and lock counts are sane.
# Usage: scripts/lab/build-bundle.sh [--recollect | --verify]
#   --recollect  re-download kubespray-offline assets (when config/offline-packages changes)
#   --verify     only check the last build (no rebuild)
set -euo pipefail; source "$(dirname "$0")/lab.env"; [ -z "${LAB_ENV:-}" ] || source "${LAB_ENV}"
MODE=${1:-build}
if [ "$BUILDER" != "$BASTION" ]; then
  [ -n "${BASTION_DATA_VOLUME_ID:-}" ] || die "generated lab.env is missing BASTION_DATA_VOLUME_ID"
  log "preparing the Terraform-managed bastion data volume"
  on_bastion <<EOF
serial=${BASTION_DATA_VOLUME_ID:0:20}
device=\$(lsblk -dnpo PATH,SERIAL | awk -v serial="\$serial" '\$2 == serial {print \$1}')
[ -b "\$device" ] || { echo "bastion data volume ${BASTION_DATA_VOLUME_ID} is not attached"; exit 1; }
if ! sudo blkid "\$device" >/dev/null 2>&1; then
  sudo mkfs.ext4 -F -L opencenter-data "\$device"
fi
uuid=\$(sudo blkid -s UUID -o value "\$device")
sudo mkdir -p /opt/opencenter
grep -q "^UUID=\$uuid " /etc/fstab || echo "UUID=\$uuid /opt/opencenter ext4 defaults,nofail 0 2" | sudo tee -a /etc/fstab >/dev/null
mountpoint -q /opt/opencenter || sudo mount /opt/opencenter
sudo chown "\$USER:\$USER" /opt/opencenter
df -h /opt/opencenter
EOF
fi
on_builder <<EOF
cd $BUILD_SRC
LOG=/opt/opencenter/airgap-build/logs/build.log
mkdir -p "\$(dirname "\$LOG")" /opt/opencenter/zarf-tmp
if [ ! -x .venv/bin/opencenter-airgap ]; then
  if ! python3 -m venv --help >/dev/null 2>&1 || ! python3 -m venv .venv 2>/dev/null; then
    rm -rf .venv
    deadline=\$((SECONDS + 300))
    locks=(/var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock /var/cache/apt/archives/lock)
    while sudo fuser "\${locks[@]}" >/dev/null 2>&1; do
      (( SECONDS < deadline )) || { echo "timed out waiting for builder apt/dpkg locks"; sudo fuser -v "\${locks[@]}" || true; exit 1; }
      echo "waiting for builder apt/dpkg activity to finish..."
      sleep 5
    done
    sudo apt-get update
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv
    python3 -m venv .venv
  fi
  PIP_CONFIG_FILE=/dev/null .venv/bin/pip install -e .
fi
[ -r config/versions.env ] || .venv/bin/opencenter-airgap init --template openstack
if ! command -v zarf >/dev/null 2>&1; then
  ZARF_VERSION=\$(awk '\$1 == "zarf_version:" {print \$2; exit}' profiles/default.yaml)
  [ -n "\$ZARF_VERSION" ] || { echo "profiles/default.yaml has no zarf_version"; exit 1; }
  case \$(uname -m) in x86_64) ZARF_ARCH=amd64;; aarch64|arm64) ZARF_ARCH=arm64;; *) echo "unsupported Zarf architecture: \$(uname -m)"; exit 1;; esac
  ZARF_FILE=zarf_v\${ZARF_VERSION}_Linux_\${ZARF_ARCH}
  ZARF_URL=https://github.com/zarf-dev/zarf/releases/download/v\${ZARF_VERSION}
  ZARF_TMP=\$(mktemp -d)
  trap 'rm -rf "\$ZARF_TMP"' EXIT
  curl -fsSL "\$ZARF_URL/checksums.txt" -o "\$ZARF_TMP/checksums.txt"
  curl -fL "\$ZARF_URL/\$ZARF_FILE" -o "\$ZARF_TMP/\$ZARF_FILE"
  (cd "\$ZARF_TMP" && grep "  \$ZARF_FILE\$" checksums.txt | sha256sum -c -)
  sudo install -m 0755 "\$ZARF_TMP/\$ZARF_FILE" /usr/local/bin/zarf
  rm -rf "\$ZARF_TMP"
  trap - EXIT
fi
pgrep -f "opencenter-airgap build" >/dev/null && { echo "a build is already running"; exit 1; }
SOURCES_BACKUP=
restore_sources() {
  [ -z "\$SOURCES_BACKUP" ] || sudo cp "\$SOURCES_BACKUP" /etc/apt/sources.list.d/ubuntu.sources
}
trap restore_sources EXIT
if [ "$MODE" = --verify ]; then
  START=\$(stat -c %Y build/.completed 2>/dev/null || echo 0)   # packages must be newer than the build's markers
else
  if [ "$MODE" = --recollect ]; then  # this lab VM keeps Ubuntu sources disabled (it is also the bastion)
    if [ -f /etc/apt/sources.list.d/ubuntu.sources.original ]; then
      SOURCES_BACKUP=\$(mktemp)
      sudo cp /etc/apt/sources.list.d/ubuntu.sources "\$SOURCES_BACKUP"
      sudo cp /etc/apt/sources.list.d/ubuntu.sources.original /etc/apt/sources.list.d/ubuntu.sources
    fi
    rm -f build/.completed/collect_kubespray_offline
  fi
  rm -f build/.completed/organize_assets_for_zarf
  START=\$(date +%s)
  build_attempt=1
  while ! PIP_CONFIG_FILE=/dev/null TMPDIR=/opt/opencenter/zarf-tmp .venv/bin/opencenter-airgap build --clean > \$LOG 2>&1; do
    if [ \$build_attempt -ge 3 ] || ! grep -q 'jwt:expired' \$LOG; then
      tail -n 120 \$LOG
      exit 1
    fi
    echo "GitHub returned an expired release-asset token; retrying clean build (\$build_attempt/3)" >&2
    build_attempt=\$((build_attempt + 1))
    sleep 5
  done
  restore_sources
  SOURCES_BACKUP=
fi
if grep -q "Build failed" \$LOG; then grep -A4 "Build failed" \$LOG; exit 1; fi
# The init package keeps its upstream mtime; only the openCenter packages are rebuilt.
compgen -G 'dist/zarf-package-*.zst' >/dev/null || { echo "build produced no Zarf packages"; exit 1; }
for f in dist/zarf-package-*.zst; do
  [ \$(stat -c %Y "\$f") -ge \$START ] || { echo "stale \$f (older than this build)"; exit 1; }
done
(cd dist && sha256sum --quiet -c SHA256SUMS)
python3 -c "import json; l=json.load(open('build/services/services.lock.json')); e=l['errors']; \
print(f\"{len(l['images'])} images, {len(l['charts'])} charts, helm {l['tools']['helm']['version']}, errors {e}\"); exit(1 if e else 0)"
ls -la --time-style=+%F_%H:%M dist/zarf-package-*.zst | awk '{print \$6, \$7}'
echo "bundle ready in $DIST"
EOF
if [ "$BUILDER" != "$BASTION" ]; then
  log "transferring verified bundle directly from builder to bastion"
  # Do not relay multi-gigabyte packages through the operator workstation.
  # Install a dedicated transfer key over the existing control connections,
  # then let the bastion pull with resumable rsync over the private lab network.
  bastion_ssh 'umask 077; mkdir -p ~/.ssh; [ -s ~/.ssh/opencenter-builder-transfer ] || ssh-keygen -q -t ed25519 -N "" -f ~/.ssh/opencenter-builder-transfer; cat ~/.ssh/opencenter-builder-transfer.pub' \
    | builder_ssh 'umask 077; mkdir -p ~/.ssh; touch ~/.ssh/authorized_keys; key=$(cat); grep -qxF "$key" ~/.ssh/authorized_keys || printf "%s\n" "$key" >> ~/.ssh/authorized_keys'
  bastion_ssh "sudo mkdir -p $BUILD_SRC && sudo chown -R \$USER:\$USER /opt/opencenter && rsync -a --partial --info=progress2 -e 'ssh -i ~/.ssh/opencenter-builder-transfer -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null' '$BUILDER:$DIST/' '$DIST/'"
  bastion_ssh "cd $DIST && sha256sum --quiet -c SHA256SUMS"
fi
