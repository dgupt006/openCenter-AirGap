#!/usr/bin/env python3
"""
Generate Kubespray offline.yml configuration from template.

This script creates the offline.yml file that configures Kubespray to use
the bastion host as the source for all container images, binaries, and packages.
"""

import argparse
import logging
import sys
from pathlib import Path
from typing import Dict, Any

try:
    from opencenter_build.logging import setup_logging, get_logger
except ImportError:  # running on the bastion without the builder package installed

    def setup_logging(level: int = logging.INFO) -> None:
        logging.basicConfig(level=level, format="%(levelname)s %(message)s", stream=sys.stderr)

    def get_logger(name: str) -> logging.Logger:
        return logging.getLogger(name)


logger = get_logger(__name__)


def generate_offline_yml(bastion_ip: str, registry_port: int = 35000, nginx_port: int = 80) -> str:
    """
    Generate offline.yml content with bastion IP substituted.

    Args:
        bastion_ip: IP address of the bastion host
        registry_port: Port for the container registry (default: 35000)
        nginx_port: Port for the nginx file server (default: 80)

    Returns:
        String content of the offline.yml file
    """

    # Build the configuration URLs
    registry_host = f"{bastion_ip}:{registry_port}"
    http_server = (
        f"http://{bastion_ip}" if nginx_port == 80 else f"http://{bastion_ip}:{nginx_port}"
    )

    offline_yml = f"""---
## Global Offline settings
### Private Container Image Registry
registry_host: "{registry_host}"
http_server: "{http_server}"
files_repo: "{{{{ http_server }}}}/files"

### OS package repositories
yum_repo: "{{{{ http_server }}}}/rpms"
ubuntu_repo: "{{{{ http_server }}}}/debs"

## Container Registry overrides
kube_image_repo: "{{{{ registry_host }}}}"
gcr_image_repo: "{{{{ registry_host }}}}"
github_image_repo: "{{{{ registry_host }}}}"
docker_image_repo: "{{{{ registry_host }}}}"
quay_image_repo: "{{{{ registry_host }}}}"
local_path_provisioner_helper_image_repo: "{{{{ registry_host }}}}/busybox"

## Containerd registry configuration
containerd_registries_mirrors:
  - prefix: "{{{{ registry_host }}}}"
    mirrors:
      - host: "http://{{{{ registry_host }}}}"
        capabilities: ["pull", "resolve"]
        skip_verify: true
  - prefix: "registry.k8s.io"
    mirrors:
      - host: "http://{{{{ registry_host }}}}"
        capabilities: ["pull", "resolve"]
        skip_verify: true
  - prefix: "docker.io"
    mirrors:
      - host: "http://{{{{ registry_host }}}}"
        capabilities: ["pull", "resolve"]
        skip_verify: true
  - prefix: "gcr.io"
    mirrors:
      - host: "http://{{{{ registry_host }}}}"
        capabilities: ["pull", "resolve"]
        skip_verify: true
  - prefix: "ghcr.io"
    mirrors:
      - host: "http://{{{{ registry_host }}}}"
        capabilities: ["pull", "resolve"]
        skip_verify: true
  - prefix: "quay.io"
    mirrors:
      - host: "http://{{{{ registry_host }}}}"
        capabilities: ["pull", "resolve"]
        skip_verify: true

## Download URLs
# Paths mirror the kubespray-offline ``outputs/files`` layout served by nginx
# on the bastion (see upstream kubespray-offline offline.yml). Keep in sync
# with that layout; a mismatch only shows up as 404s during cluster.yml.
kubeadm_download_url: "{{{{ files_repo }}}}/kubernetes/v{{{{ kube_version }}}}/kubeadm"
kubectl_download_url: "{{{{ files_repo }}}}/kubernetes/v{{{{ kube_version }}}}/kubectl"
kubelet_download_url: "{{{{ files_repo }}}}/kubernetes/v{{{{ kube_version }}}}/kubelet"
etcd_download_url: "{{{{ files_repo }}}}/kubernetes/etcd/etcd-v{{{{ etcd_version }}}}-linux-{{{{ image_arch }}}}.tar.gz"
cni_download_url: "{{{{ files_repo }}}}/kubernetes/cni/cni-plugins-linux-{{{{ image_arch }}}}-v{{{{ cni_version }}}}.tgz"
crictl_download_url: "{{{{ files_repo }}}}/kubernetes/cri-tools/crictl-v{{{{ crictl_version }}}}-{{{{ ansible_system | lower }}}}-{{{{ image_arch }}}}.tar.gz"
calicoctl_download_url: "{{{{ files_repo }}}}/kubernetes/calico/v{{{{ calico_ctl_version }}}}/calicoctl-linux-{{{{ image_arch }}}}"
calico_crds_download_url: "{{{{ files_repo }}}}/kubernetes/calico/crds.yaml"
ciliumcli_download_url: "{{{{ files_repo }}}}/cilium-cli/v{{{{ cilium_cli_version }}}}/cilium-linux-{{{{ image_arch }}}}.tar.gz"
helm_download_url: "{{{{ files_repo }}}}/helm-v{{{{ helm_version }}}}-linux-{{{{ image_arch }}}}.tar.gz"
crun_download_url: "{{{{ files_repo }}}}/crun-{{{{ crun_version }}}}-linux-{{{{ image_arch }}}}"
kata_containers_download_url: "{{{{ files_repo }}}}/kata-static-{{{{ kata_containers_version }}}}-{{{{ image_arch }}}}.tar.xz"
runc_download_url: "{{{{ files_repo }}}}/runc/v{{{{ runc_version }}}}/runc.{{{{ image_arch }}}}"
nerdctl_download_url: "{{{{ files_repo }}}}/nerdctl-{{{{ nerdctl_version }}}}-{{{{ ansible_system | lower }}}}-{{{{ image_arch }}}}.tar.gz"
containerd_download_url: "{{{{ files_repo }}}}/containerd-{{{{ containerd_version }}}}-linux-{{{{ image_arch }}}}.tar.gz"
crio_download_url: "{{{{ files_repo }}}}/cri-o.{{{{ image_arch }}}}.v{{{{ crio_version }}}}.tar.gz"
skopeo_download_url: "{{{{ files_repo }}}}/skopeo/v{{{{ skopeo_version }}}}/skopeo-linux-{{{{ image_arch }}}}"
gvisor_runsc_download_url: "{{{{ files_repo }}}}/gvisor/{{{{ gvisor_version }}}}/{{{{ ansible_architecture }}}}/runsc"
gvisor_containerd_shim_runsc_download_url: "{{{{ files_repo }}}}/gvisor/{{{{ gvisor_version }}}}/{{{{ ansible_architecture }}}}/containerd-shim-runsc-v1"
youki_download_url: "{{{{ files_repo }}}}/youki-{{{{ youki_version }}}}-{{{{ ansible_architecture }}}}-gnu.tar.gz"
yq_download_url: "{{{{ files_repo }}}}/yq/v{{{{ yq_version }}}}/yq_linux_{{{{ image_arch }}}}"
cri_dockerd_download_url: "{{{{ files_repo }}}}/cri-dockerd-{{{{ cri_dockerd_version }}}}.{{{{ image_arch }}}}.tgz"
gateway_api_crds_download_url: "{{{{ files_repo }}}}/standard-install.yaml"
prometheus_operator_crds_download_url: "{{{{ files_repo }}}}/stripped-down-crds.yaml"

## Download configuration
download_run_once: true
download_localhost: false

## Write artifacts/admin.conf (and a kubectl binary) into the inventory so
## deploy_kubespray.sh can export a kubeconfig on the bastion.
kubeconfig_localhost: true
kubectl_localhost: true
"""

    return offline_yml


def main():
    """Main entry point for the script."""
    parser = argparse.ArgumentParser(description="Generate Kubespray offline.yml configuration")
    parser.add_argument("--bastion-ip", required=True, help="IP address of the bastion host")
    parser.add_argument(
        "--registry-port",
        type=int,
        default=35000,
        help="Port for the container registry (default: 35000)",
    )
    parser.add_argument(
        "--nginx-port", type=int, default=80, help="Port for the nginx file server (default: 80)"
    )
    parser.add_argument("--output", type=Path, help="Output file path (default: stdout)")
    parser.add_argument("--verbose", action="store_true", help="Enable verbose logging")

    args = parser.parse_args()

    # Setup logging
    log_level = logging.DEBUG if args.verbose else logging.INFO
    setup_logging(level=log_level)

    logger.info("Generating offline.yml configuration")
    logger.debug(f"Bastion IP: {args.bastion_ip}")
    logger.debug(f"Registry port: {args.registry_port}")
    logger.debug(f"Nginx port: {args.nginx_port}")

    # Generate the offline.yml content
    offline_yml = generate_offline_yml(
        bastion_ip=args.bastion_ip, registry_port=args.registry_port, nginx_port=args.nginx_port
    )

    # Write to file or stdout
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(offline_yml)
        logger.info(f"Generated offline.yml at: {args.output}")
    else:
        print(offline_yml)

    logger.info("offline.yml generation complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
