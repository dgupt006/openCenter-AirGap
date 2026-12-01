"""Zarf package manifest generation.

This module provides functionality for generating zarf.yaml manifests from
build configuration. It creates Zarf package definitions with components for
images, charts, repositories, files, and deployment actions.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from opencenter_build.config import BuildConfig
from opencenter_build.exceptions import ConfigError


def _normalize_repo_url(url: str) -> str:
    url = url.strip().lower()
    for prefix in ("ssh://git@", "https://", "http://", "git@"):
        url = url.removeprefix(prefix)
    return url.replace(":", "/").removesuffix("/").removesuffix(".git")


@dataclass
class ZarfGenerator:
    """Generates Zarf package manifests from build configuration.

    The ZarfGenerator creates zarf.yaml files that define Zarf packages for
    air-gapped deployments. It generates components for container images,
    Helm charts, Git repositories, binary files, and deployment actions.

    Attributes:
        config: Build configuration with versions and paths
        install_path: Absolute install directory on the bastion. Zarf does
            not substitute deploy-time variables (``###ZARF_VAR_*###``) in
            ``files[].target`` or in action ``cmd``/``dir`` fields, so the
            path is resolved when the manifest is generated.
    """

    config: BuildConfig
    install_path: str = "/opt/opencenter"
    #: services lock of a profile build (build/services/services.lock.json)
    services_lock: Path | None = None

    def generate(self, output: Path = Path("zarf.yaml")) -> None:
        """Generate zarf.yaml from configuration.

        Creates a complete Zarf package definition with metadata, variables,
        and components. The generated manifest follows Zarf v0.32+ schema.

        Args:
            output: Output path for zarf.yaml (default: "zarf.yaml")

        Raises:
            ConfigError: If manifest generation or writing fails

        Example:
            >>> config = BuildConfig.from_env_file(Path("config/versions.env"))
            >>> generator = ZarfGenerator(config)
            >>> generator.generate(Path("zarf.yaml"))
        """
        try:
            manifest = self._create_manifest()
            self._write_manifest(manifest, output)
        except Exception as exc:
            raise ConfigError(f"Failed to generate Zarf manifest: {exc}") from exc

    def _create_manifest(self) -> dict[str, Any]:
        """Create complete Zarf manifest structure.

        Returns:
            Dictionary representing complete zarf.yaml structure
        """
        return {
            "kind": "ZarfPackageConfig",
            "metadata": self._create_metadata(),
            "variables": self._create_variables(),
            "components": self._create_components(),
        }

    def _create_metadata(self) -> dict[str, Any]:
        """Create metadata section.

        Returns:
            Metadata dictionary with package information
        """
        return {
            "name": "opencenter-airgap",
            "description": "Air-gapped Kubernetes cluster deployment with Kubespray",
            "version": self.config.opencenter_gitops_base_version.lstrip("v"),
            "architecture": self.config.target_arch,
            "authors": "openCenter Team",
            "url": "https://github.com/opencenter/opencenter-airgap",
            "vendor": "openCenter",
        }

    def _create_variables(self) -> list[dict[str, Any]]:
        """Create variables section.

        Returns:
            List of Zarf variable definitions
        """
        return [
            {
                "name": "DEPLOYMENT_MODE",
                "description": "Deployment mode: baremetal or openstack",
                "default": "baremetal",
                "prompt": False,
            },
            {
                "name": "BASTION_IP",
                "description": "IP address of bastion host",
                "default": "",
                "prompt": True,
            },
            {
                "name": "SSH_USER",
                "description": "SSH user for node access",
                "default": "deployer",
                "prompt": False,
            },
            {
                "name": "INSTALL_PATH",
                "description": (
                    "Installation directory on bastion (fixed when the package is "
                    "built; Zarf cannot relocate file targets at deploy time)"
                ),
                "default": self.install_path,
                "prompt": False,
            },
            {
                "name": "REGISTRY_PORT",
                "description": "Local registry port",
                "default": "35000",
                "prompt": False,
            },
            {
                "name": "NGINX_PORT",
                "description": "Nginx file server port",
                "default": "80",
                "prompt": False,
            },
        ]

    def _create_components(self) -> list[dict[str, Any]]:
        """Create all Zarf components.

        Returns:
            List of component definitions
        """
        return [
            self._create_bootstrap_component(),
            self._create_terraform_component(),
            self._create_repos_component(),
            self._create_kubespray_component(),
            self._create_images_component(),
            self._create_deploy_component(),
        ]

    def _create_bootstrap_component(self) -> dict[str, Any]:
        """Create bootstrap-tools component.

        Provides Python environment and deployment scripts.

        Returns:
            Bootstrap component definition
        """
        root = self.install_path
        return {
            "name": "bootstrap-tools",
            "description": "Python environment and deployment scripts",
            "required": True,
            "files": [
                {
                    "source": "assets/python-wheels/",
                    "target": f"{root}/python-wheels/",
                    "executable": False,
                },
                {
                    "source": "assets/target-scripts/",
                    "target": f"{root}/target-scripts/",
                    "executable": True,
                },
                {
                    # Bastion-side deployment helpers (deploy_kubespray.sh,
                    # configure_nodes_offline.sh, node-prep playbook, ...).
                    "source": "scripts/deploy/",
                    "target": f"{root}/scripts/",
                    "executable": True,
                },
            ],
            "actions": {
                "onDeploy": {
                    "after": [
                        {
                            "cmd": f"python3 -m venv {root}/venv",
                            "description": "Create Python virtual environment",
                        },
                        {
                            "cmd": (
                                f"mkdir -p {root}/python-wheels-flat && "
                                f"find {root}/python-wheels -type f "
                                "-name '*.whl' -exec ln -sf {} "
                                f"{root}/python-wheels-flat/ \\; && "
                                f"{root}/venv/bin/pip install "
                                f"--no-index --find-links={root}/python-wheels-flat/ "
                                "ansible jinja2 netaddr"
                            ),
                            "description": "Install Python dependencies",
                        },
                    ]
                }
            },
        }

    def _create_terraform_component(self) -> dict[str, Any]:
        """Create terraform-providers component.

        Provides Terraform provider mirror for OpenStack deployments.

        Returns:
            Terraform component definition
        """
        return {
            "name": "terraform-providers",
            "description": "Terraform provider filesystem mirror for OpenStack",
            "required": False,
            "files": [
                {
                    "source": "assets/terraform-mirror/",
                    "target": f"{self.install_path}/terraform-mirror/",
                    "executable": False,
                }
            ],
            "actions": {
                "onDeploy": {
                    "after": [
                        {
                            "cmd": f"mkdir -p {self.install_path}/terraform-cache",
                            "description": "Create Terraform cache directory",
                        },
                        {
                            "cmd": self._create_terraformrc_command(),
                            "description": "Configure Terraform filesystem mirror",
                        },
                    ]
                }
            },
        }

    def _create_terraformrc_command(self) -> str:
        """Create command to write .terraformrc configuration.

        Returns:
            Shell command string to create .terraformrc
        """
        terraformrc_content = f"""
plugin_cache_dir   = "{self.install_path}/terraform-cache"
disable_checkpoint = true

provider_installation {{
  filesystem_mirror {{
    path    = "{self.install_path}/terraform-mirror"
    include = ["*/*"]
  }}
  direct {{
    exclude = ["*/*"]
  }}
}}
"""
        return f"cat > /root/.terraformrc << 'EOF'\n{terraformrc_content}\nEOF"

    def _create_repos_component(self) -> dict[str, Any]:
        """Create git-repositories component.

        Reads repositories from component manifest and creates Zarf repos
        component. Zarf will clone these during package creation.

        Returns:
            Repositories component definition
        """
        manifest_path = Path("config/components.yaml")
        repos_list = []

        if manifest_path.exists():
            try:
                from opencenter_build.component_manifest import read_manifest

                manifest = read_manifest(manifest_path)
                for repo in manifest.repositories:
                    ref = repo.ref
                    # Zarf resolves repository refs as tags.  Mutable branch
                    # names such as master/main (and the default HEAD) are
                    # therefore not valid package refs.  Pin a checked-out
                    # local repository to its commit so package creation is
                    # reproducible and does not depend on a tag existing.
                    if ref in {"HEAD", "master", "main"}:
                        local_repo = Path("build") / repo.name
                        git_dir = local_repo / ".git"
                        if git_dir.exists():
                            import subprocess

                            result = subprocess.run(
                                ["git", "-C", str(local_repo), "rev-parse", "HEAD"],
                                capture_output=True,
                                text=True,
                                check=True,
                            )
                            ref = result.stdout.strip()
                    repos_list.append(f"{repo.url}@{ref}")
            except Exception:
                # If manifest read fails, return empty component
                pass

        # Profile builds: gitops-base is whatever the services were rendered
        # from (the openCenter-cli pin or the profile override), at the exact
        # commit recorded in the services lock. It replaces any versions.env
        # entry for the same repository.
        lock_base = self._services_lock_gitops_base()
        if lock_base:
            same = _normalize_repo_url(lock_base["url"])
            repos_list = [r for r in repos_list if _normalize_repo_url(r.rsplit("@", 1)[0]) != same]
            repos_list.append(f"{lock_base['url']}@{lock_base['commit']}")

        return {
            "name": "git-repositories",
            "description": "Git repositories for Kubespray and GitOps",
            "required": True,
            "repos": repos_list,
        }

    # ------------------------------------------------------------------ profile builds

    def generate_profile_packages(self, out_dir: Path, project_root: Path | None = None) -> dict[str, Path]:
        """Write the two package definitions of a profile build.

        * ``bastion``: everything the bastion needs without a cluster (offline
          repositories, Kubespray payload, tools, bastion container images,
          services lock). Deployed with ``zarf package deploy`` before any
          cluster exists.
        * ``services``: openCenter service images, gitops-base and Helm charts.
          Deployed after the cluster is up and ``zarf init`` has run (it needs
          Zarf's registry and Git server endpoints).

        Sources are absolute paths so each package can be created from its own
        directory.
        """
        import json

        if self.services_lock is None or not self.services_lock.exists():
            raise ConfigError("profile packages need build/services/services.lock.json")
        root = (project_root or Path.cwd()).resolve()
        lock = json.loads(self.services_lock.read_text())
        services_dir = self.services_lock.resolve().parent
        version = self._create_metadata()["version"]
        paths: dict[str, Path] = {}
        for name, manifest in (
            ("bastion", self._bastion_manifest(root, services_dir, lock, version)),
            ("services", self._services_manifest(services_dir, lock, version)),
        ):
            path = out_dir / name / "zarf.yaml"
            self._write_manifest(manifest, path)
            paths[name] = path
        return paths

    def _absolute(self, component: dict[str, Any], root: Path) -> dict[str, Any]:
        for entry in component.get("files", []):
            if not Path(entry["source"]).is_absolute():
                trailing = "/" if entry["source"].endswith("/") else ""
                entry["source"] = f"{(root / entry['source']).resolve()}{trailing}"
        return component

    def _bastion_manifest(self, root: Path, services_dir: Path, lock: dict[str, Any], version: str) -> dict[str, Any]:
        bin_dir = f"{self.install_path}/bin"
        svc_dir = f"{self.install_path}/services"
        tools = ["opencenter", "flux", "helm", "kustomize", "sops", "zarf", "tofu"]
        oc_tools = {
            "name": "oc-tools",
            "description": "openCenter CLI, Flux, Helm, kustomize, sops, Zarf and the services lock",
            "required": True,
            "files": [
                {"source": str(services_dir / t), "target": f"{bin_dir}/{t}", "executable": True}
                for t in tools
            ] + [
                {"source": str(services_dir / "services.lock.json"), "target": f"{svc_dir}/services.lock.json"},
                {"source": str(services_dir / lock["zarf"]["init_package"]),
                 "target": f"{self.install_path}/zarf/{lock['zarf']['init_package']}"},
            ],
        }
        bastion_images = {
            "name": "oc-bastion-images",
            "description": "Container images that run on the bastion (Git server)",
            "required": True,
            "files": [
                {"source": str(services_dir / "bastion-images" / img["file"]),
                 "target": f"{self.install_path}/bastion-images/{img['file']}"}
                for img in lock.get("bastion_images", [])
            ],
        }
        # Files only (no cluster needed): charts, the vendored gitops-base ref
        # and the assets deploy_cluster.sh uses to build Kubernetes like
        # openCenter-cli. Images and repos are in the services package.
        base = lock["gitops_base"]
        files_component = {
            "name": "oc-cluster-files",
            "description": "Helm charts, gitops-base airgap ref, Kubespray module, OpenTofu mirror, Calico",
            "required": True,
            "files": [
                {"source": f"{services_dir / 'charts'}/", "target": f"{svc_dir}/charts/"},
                {"source": f"{services_dir / 'cluster-assets'}/", "target": f"{self.install_path}/cluster-assets/"},
            ] + ([{"source": str(services_dir / base["airgap_bundle"]),
                   "target": f"{svc_dir}/{base['airgap_bundle']}"}] if base.get("airgap_bundle") else []),
        }
        deploy = self._create_deploy_component()
        # Re-runnable wrapper around setup-all.sh (busy nerdctl/runc binaries).
        deploy["actions"]["onDeploy"]["after"] = [
            {
                "cmd": f"{self.install_path}/scripts/bastion/setup-bastion.sh",
                "description": "Setup bastion services (nginx, registry, Python)",
            },
            {
                "cmd": f"{self.install_path}/scripts/bastion/start-gitea.sh",
                "description": "Start the bastion Git server (Gitea) used by Zarf and Flux",
            },
        ]
        components = [
            self._absolute(self._create_bootstrap_component(), root),
            self._absolute(self._create_terraform_component(), root),
            self._absolute(self._create_kubespray_component(), root),
            oc_tools,
            bastion_images,
            files_component,
            deploy,
        ]
        metadata = {**self._create_metadata(), "name": "opencenter-airgap-bastion",
                    "description": "openCenter air-gap bastion: offline repositories, Kubespray, tools"}
        return {"kind": "ZarfPackageConfig", "metadata": metadata,
                "variables": self._create_variables(), "components": components}

    def _services_manifest(self, services_dir: Path, lock: dict[str, Any], version: str) -> dict[str, Any]:
        base = lock["gitops_base"]
        # Pods reference floating images by tag (catalog:latest, ...). The Zarf
        # agent rewrites such a reference to "<tag>-zarf-<crc>", which Zarf only
        # pushes for images packaged *by tag*. Package both the tag and the
        # digest pinned at build time; the lock keeps the pinned digest.
        images = set(lock["images"]) | set((lock.get("floating_pins") or {}).keys())
        # The overlay's GitRepository asks for the ref the CLI pins (a tag, or a
        # branch for branch builds), so the mirror must carry that ref name.
        if base.get("kind") == "tag":
            base_ref = base["ref"]
        elif base.get("kind") == "branch":
            base_ref = f"refs/heads/{base['ref']}"
        else:
            base_ref = base["commit"]
        components = [
            {
                "name": "oc-images",
                "description": "Container images of the bundled openCenter services",
                "required": True,
                "images": sorted(images),
            },
            {
                "name": "oc-gitops-base",
                "description": f"openCenter gitops-base {base['ref']} ({base['commit'][:12]})",
                "required": True,
                "repos": [f"{base['url']}@{base_ref}"],
            },
        ]
        # Images and repos only: the bastion pushes them with
        # `zarf package mirror-resources` (no cluster, no Zarf agent); charts
        # and other files ship in the bastion package.
        metadata = {**self._create_metadata(), "name": "opencenter-airgap-services",
                    "description": "openCenter platform services: images, gitops-base, charts"}
        return {"kind": "ZarfPackageConfig", "metadata": metadata, "components": components}

    def _services_lock_gitops_base(self) -> dict[str, str] | None:
        """gitops-base {url, commit} from the services lock, if this is a profile build."""
        if self.services_lock is None or not self.services_lock.exists():
            return None
        import json

        base = json.loads(self.services_lock.read_text()).get("gitops_base") or {}
        if base.get("url") and base.get("commit"):
            return {"url": base["url"], "commit": base["commit"]}
        return None

    def _create_kubespray_component(self) -> dict[str, Any]:
        """Create kubespray-core component.

        Provides Kubespray playbooks, K8s binaries, and package repositories.

        Returns:
            Kubespray component definition
        """
        return {
            "name": "kubespray-core",
            "description": "Complete kubespray-offline payload in its native layout",
            "required": True,
            "files": [
                {
                    # The upstream setup scripts use relative paths such as
                    # ./files, ./images, ./debs and ./pypi.  Keep the original
                    # output tree intact instead of flattening it into unrelated
                    # Zarf components.
                    "source": "build/kubespray-offline/outputs/",
                    "target": f"{self.install_path}/offline/",
                    "executable": False,
                    "template": False,
                },
            ],
        }

    def _create_images_component(self) -> dict[str, Any]:
        """Create k8s-images component from discovered images.

        Reads image list from config/all-images.txt and creates a component
        that loads images into local registry on deployment.

        Returns:
            Images component definition
        """
        image_list = Path("config/all-images.txt")
        images: list[str] = []
        if image_list.is_file():
            images = sorted(
                {
                    line.strip()
                    for line in image_list.read_text().splitlines()
                    if self._is_packageable_image(line.strip())
                }
            )

        component: dict[str, Any] = {
            "name": "k8s-images",
            "description": "Container images for Kubernetes and core services",
            "required": False,
        }
        if images:
            component["images"] = images
        return component

    @staticmethod
    def _is_packageable_image(image: str) -> bool:
        """Reject malformed scanner output before handing it to Zarf."""
        structurally_valid = bool(
            image
            and not image.startswith("#")
            and "://" not in image
            and not any(char.isspace() for char in image)
            and not image.startswith(("/", ":"))
            and not image.endswith(("/", ":"))
            and any(char.isalnum() for char in image)
        )
        if not structurally_valid:
            return False

        name = image.split("@", 1)[0]
        if name.rfind(":") > name.rfind("/"):
            name = name[: name.rfind(":")]
        if name != name.lower():
            return False

        # Unqualified names are ambiguous and are commonly produced from
        # templated variable names (for example ``kube-ovn:v1``).  Permit only
        # the small set of Docker Official Images that intentionally use the
        # shorthand form; release images otherwise need an explicit namespace
        # or registry.
        if "/" not in name and name not in {
            "alpine",
            "busybox",
            "nginx",
            "postgres",
            "redis",
            "registry",
        }:
            return False

        # Air-gap releases must be reproducible.  Scanner output may contain
        # untagged examples or floating ``latest`` references alongside the
        # concrete version that is actually used by the release.
        if "@" in image:
            return bool(image.split("@", 1)[1])
        tag_separator = image.rfind(":")
        if tag_separator <= image.rfind("/"):
            return False
        return image[tag_separator + 1 :].lower() != "latest"

    def _create_image_load_command(self) -> str:
        """Create command to load images into registry.

        Returns:
            Shell command string to load and push images
        """
        root = self.install_path
        return f"""if [ -d "{root}/images" ] && [ "$(ls -A {root}/images 2>/dev/null)" ]; then
  podman ps -q -f name=local-registry | grep . || podman run -d -p "${{ZARF_VAR_REGISTRY_PORT:-35000}}":5000 -v /var/lib/registry:/var/lib/registry --restart=always --name local-registry registry:2.8.3
  {root}/target-scripts/load-push-all-images.sh
else
  echo "No images directory found, skipping image loading"
fi"""

    def _create_deploy_component(self) -> dict[str, Any]:
        """Create deploy-cluster component.

        Orchestrates bastion setup including nginx, registry, and Python venv.

        Returns:
            Deploy component definition
        """
        return {
            "name": "deploy-cluster",
            "description": "Cluster deployment orchestration",
            "required": True,
            "actions": {
                "onDeploy": {
                    "after": [
                        {
                            "cmd": (
                                f"chmod +x {self.install_path}/offline/*.sh && "
                                "./setup-all.sh"
                            ),
                            "description": "Setup bastion services (nginx, registry, Python)",
                            "dir": f"{self.install_path}/offline",
                        }
                    ]
                }
            },
        }

    def _write_manifest(self, manifest: dict[str, Any], output: Path) -> None:
        """Write manifest to YAML file.

        Args:
            manifest: Manifest dictionary to write
            output: Output file path

        Raises:
            ConfigError: If file cannot be written
        """
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            content = yaml.safe_dump(
                manifest,
                default_flow_style=False,
                sort_keys=False,
                width=120,
                indent=2,
            )
            output.write_text(content)
        except Exception as exc:
            raise ConfigError(f"Failed to write manifest to {output}: {exc}") from exc
