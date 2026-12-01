#!/bin/bash
# Run kubespray-offline's setup-all.sh so that it is safe to re-run.
#
# install-containerd.sh copies nerdctl and runc over the existing binaries with
# `cp`. On a bastion that already runs containers (registry, nginx, gitea),
# nerdctl keeps one logging helper per container alive, so `cp` fails with
# "Text file busy" and a re-deploy/upgrade of the bastion package aborts.
# Renaming a busy file is allowed: running processes keep the old inode and
# the copy creates a fresh file at the original path.
set -euo pipefail

INSTALL_PATH="${INSTALL_PATH:-/opt/opencenter}"
OFFLINE_DIR="${INSTALL_PATH}/offline"
moved=()

# Fresh Ubuntu guests may start apt-daily/unattended-upgrades immediately after
# cloud-init.  The offline setup invokes apt and otherwise fails after apt's
# built-in lock timeout.  Wait for the package manager to become idle before
# entering setup-all.sh; do not remove lock files or kill a valid dpkg process.
wait_for_apt() {
    local timeout=${APT_LOCK_WAIT_SECONDS:-300}
    local deadline=$((SECONDS + timeout))
    local locks=(
        /var/lib/dpkg/lock-frontend
        /var/lib/dpkg/lock
        /var/lib/apt/lists/lock
        /var/cache/apt/archives/lock
    )

    while sudo fuser "${locks[@]}" >/dev/null 2>&1; do
        if (( SECONDS >= deadline )); then
            echo "Timed out after ${timeout}s waiting for apt/dpkg locks" >&2
            sudo fuser -v "${locks[@]}" >&2 || true
            return 1
        fi
        echo "Waiting for apt/dpkg activity to finish..."
        sleep 5
    done
}

for bin in /usr/local/bin/nerdctl /usr/local/bin/runc; do
    if [ -e "${bin}" ]; then
        sudo mv -f "${bin}" "${bin}.previous"
        moved+=("${bin}")
    fi
done

restore() {
    for bin in "${moved[@]}"; do
        # Put the previous binary back only if setup did not install a new one.
        if [ ! -e "${bin}" ] && [ -e "${bin}.previous" ]; then
            sudo mv -f "${bin}.previous" "${bin}"
        fi
    done
}
trap restore EXIT

chmod +x "${OFFLINE_DIR}"/*.sh
# Zarf creates file-target directories as 0700. nginx (non-root worker in its
# container) serves files/, debs/ and pypi/ from this tree and would answer
# every request with 403, so nodes could not fetch packages or binaries.
chmod 755 "${INSTALL_PATH}" "${OFFLINE_DIR}"
cd "${OFFLINE_DIR}"
wait_for_apt
./setup-all.sh

for bin in "${moved[@]}"; do
    sudo rm -f "${bin}.previous"
done
