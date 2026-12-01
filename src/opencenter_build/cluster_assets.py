"""Assets to build the Kubernetes cluster the way openCenter-cli does, offline.

openCenter-cli (provider openstack) renders the Kubespray inventory with
gitops-base's ``iac/provider/kubespray`` module through OpenTofu, clones
``openstack/ansible-hardening`` for OS hardening, and installs Calico with the
``tigera-operator`` Helm chart plus the operator CRDs. On the build VM this
collects the same inputs so ``deploy_cluster.sh`` can do it without network:

* ``kubespray-module/``: the module at the pinned gitops-base commit
* ``tofu-mirror/`` + ``.terraform.lock.hcl``: providers the module needs
* ``calico/``: ``tigera-operator-v<ver>.tgz`` and ``operator-crds.yaml``
* ``ansible-hardening/``: the role at the branch openCenter-cli uses
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import urllib.request
from pathlib import Path
from typing import Any

CALICO_CHARTS = "https://docs.tigera.io/calico/charts"
CALICO_CRDS = "https://raw.githubusercontent.com/projectcalico/calico/v{v}/manifests/operator-crds.yaml"
ANSIBLE_HARDENING = "https://opendev.org/openstack/ansible-hardening"


def _run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    out = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {out.stderr.strip()[-800:]}")
    return out.stdout


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def collect_cluster_assets(base_repo: Path, dest: Path, tofu: Path, helm: Path, calico_version: str,
                           hardening_ref: str, arch: str = "amd64") -> dict[str, Any]:
    # Tools are run with cwd set to work directories: use absolute paths.
    tofu, helm, base_repo, dest = tofu.resolve(), helm.resolve(), base_repo.resolve(), dest.resolve()
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)

    module_src = base_repo / "iac" / "provider" / "kubespray"
    if not (module_src / "main.tf").exists():
        raise RuntimeError(f"gitops-base has no iac/provider/kubespray at {base_repo}")
    module = dest / "kubespray-module"
    shutil.copytree(module_src, module)

    # Provider mirror: resolve the module's providers exactly once on the build
    # VM and ship the lock file, so the bastion installs the same versions.
    probe = dest / ".tofu-probe"
    probe.mkdir()
    (probe / "main.tf").write_text(f'module "kubespray-cluster" {{\n  source = "{module.resolve()}"\n}}\n')
    _run([str(tofu), "init", "-backend=false", "-input=false"], cwd=probe)
    mirror = dest / "tofu-mirror"
    _run([str(tofu), "providers", "mirror", f"-platform=linux_{arch}", str(mirror.resolve())], cwd=probe)
    shutil.copy2(probe / ".terraform.lock.hcl", dest / ".terraform.lock.hcl")
    shutil.rmtree(probe)

    calico = dest / "calico"
    calico.mkdir()
    helm_env = {"HELM_CACHE_HOME": str(dest / ".helm/cache"), "HELM_CONFIG_HOME": str(dest / ".helm/config"),
                "HELM_DATA_HOME": str(dest / ".helm/data"), "PATH": "/usr/bin:/bin"}
    _run([str(helm), "pull", "tigera-operator", "--repo", CALICO_CHARTS, "--version", f"v{calico_version}",
          "--destination", str(calico)], env=helm_env)
    shutil.rmtree(dest / ".helm", ignore_errors=True)
    chart = next(calico.glob("tigera-operator-*.tgz"))
    crds = calico / "operator-crds.yaml"
    with urllib.request.urlopen(CALICO_CRDS.format(v=calico_version), timeout=120) as resp:  # noqa: S310
        crds.write_bytes(resp.read())

    hardening = dest / "ansible-hardening"
    _run(["git", "clone", "-q", "--depth", "1", "--branch", hardening_ref, ANSIBLE_HARDENING, str(hardening)])
    hardening_commit = _run(["git", "-C", str(hardening), "rev-parse", "HEAD"]).strip()
    shutil.rmtree(hardening / ".git")

    return {
        "kubespray_module": {"path": "kubespray-module", "source": "gitops-base iac/provider/kubespray"},
        "tofu_mirror": {"path": "tofu-mirror", "lock_file": ".terraform.lock.hcl"},
        "calico": {"version": calico_version, "chart": f"calico/{chart.name}", "chart_sha256": _sha256(chart),
                   "crds": "calico/operator-crds.yaml", "crds_sha256": _sha256(crds)},
        "ansible_hardening": {"path": "ansible-hardening", "ref": hardening_ref, "commit": hardening_commit},
    }
