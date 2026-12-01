"""Build profile: *what* goes into an air-gap bundle.

The profile is read on the connected build VM only. It never contains
customer/site values (domain, credentials, IPs); those are supplied on the
bastion at deploy time. One bundle therefore serves every site that uses the
same openCenter-cli release.

Example ``profiles/default.yaml``::

    opencenter_cli: 1.0.0-rc08
    provider: openstack
    services: all                 # every service the CLI can enable
    olm_pins:
      keycloak-operator: 26.8.2
    extra_images:
      - docker.io/envoyproxy/envoy:distroless-v1.39.1
    flux_version: 2.9.3
    reference_images: reference/dfw3cli14-service-images.txt
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from opencenter_build.exceptions import ConfigError

DEFAULT_PROFILE_PATH = Path("profiles/default.yaml")

#: Service settings rendered for every bundle so a site may pick any option the
#: CLI supports without the bundle missing images. Each variant maps
#: service -> settings overlaid on the throwaway config; images are unioned.
#: openCenter-cli 1.0.0-rc08 accepts only S3-compatible object storage for
#: harbor/loki/tempo/mimir/velero/etcd-backup ("Swift is no longer supported
#: for platform bulk data"), so a single variant covers every valid choice.
DEFAULT_RENDER_VARIANTS: list[dict[str, dict[str, Any]]] = [
    {},  # S3 everywhere (placeholders filled in by service_bundle)
]


@dataclass
class BuildProfile:
    """Selection and pins that determine the bundle contents."""

    opencenter_cli: str
    provider: str = "openstack"
    region: str = "DFW3"
    arch: str = "amd64"
    #: ``"all"`` (every service in the CLI catalog) or an explicit list.
    services: str | list[str] = "all"
    #: Services removed from ``services`` (e.g. a provider that is never used).
    exclude: list[str] = field(default_factory=list)
    #: OLM package -> version. The air-gap overlay applies the same pin with
    #: Manual approval so OLM cannot upgrade past the bundled version.
    olm_pins: dict[str, str] = field(default_factory=dict)
    #: Images that only appear at runtime and are not derivable otherwise.
    extra_images: list[str] = field(default_factory=list)
    #: Strategic-merge patches the bastion adds to rendered objects, e.g. to
    #: name a bundled image where a component's built-in default is a
    #: multi-arch digest. Each: ``{"kind", "name", "patch": {...}}``; the build
    #: records the Flux Kustomization that creates the target.
    object_patches: list[dict[str, Any]] = field(default_factory=list)
    flux_version: str = "2.9.3"
    #: Pinned render/deploy tools (downloaded and checksum-verified; also bundled).
    helm_version: str = "4.3.2"  # openCenter-cli requires Helm 4
    kustomize_version: str = "5.8.1"
    sops_version: str = "3.13.3"
    kube_version: str = "1.35.4"
    #: Zarf CLI and init package (same version) shipped in the bundle.
    zarf_version: str = "1.0.1"
    #: OpenTofu renders the Kubespray inventory with gitops-base's module, as
    #: openCenter-cli does (offline, from a bundled provider mirror).
    tofu_version: str = "1.13.9"
    #: Calico installed by the bastion the way openCenter-cli installs it
    #: (tigera-operator Helm chart + operator CRDs); images go in extra_images.
    calico_version: str = "3.31.6"
    #: openstack/ansible-hardening branch openCenter-cli clones for OS hardening.
    ansible_hardening_ref: str = "stable/2025.1"
    #: Images run as containers on the bastion itself (Git server, DNS, ...).
    #: Shipped as tarballs in the bastion package, pinned by digest at build.
    bastion_images: dict[str, str] = field(
        default_factory=lambda: {"gitea": "docker.io/gitea/gitea:1.27.3-rootless"}
    )
    render_variants: list[dict[str, dict[str, Any]]] = field(
        default_factory=lambda: [dict(v) for v in DEFAULT_RENDER_VARIANTS]
    )
    #: Optional list of images a reference cluster runs; the build fails if
    #: any of them is missing from the bundle (``allow_missing`` excepted).
    reference_images: Path | None = None
    allow_missing: list[str] = field(default_factory=list)
    #: Replace floating tags (``:latest``) with ``tag@sha256:...`` at build time.
    pin_floating: bool = True
    cli_repo: str = "opencenter-cloud/openCenter-cli"
    #: Optional override of the gitops-base the CLI pins:
    #: ``{"ref": "main"}`` or ``{"url": "...", "ref": "2026.04-rc01"}``.
    #: ``ref`` may be a tag, a branch or a full commit SHA.
    gitops_base: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path = DEFAULT_PROFILE_PATH) -> BuildProfile:
        try:
            raw = yaml.safe_load(path.read_text()) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise ConfigError(f"cannot read build profile {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError(f"build profile {path} must be a mapping")
        known = set(cls.__dataclass_fields__)
        unknown = sorted(set(raw) - known)
        if unknown:
            raise ConfigError(f"unknown keys in {path}: {', '.join(unknown)}")
        if not raw.get("opencenter_cli"):
            raise ConfigError(f"{path}: 'opencenter_cli' (release tag, branch or commit SHA) is required")
        raw["opencenter_cli"] = str(raw["opencenter_cli"])
        gitops_base = raw.get("gitops_base") or {}
        if not isinstance(gitops_base, dict) or set(gitops_base) - {"url", "ref"}:
            raise ConfigError(f"{path}: 'gitops_base' accepts only 'url' and 'ref'")
        if gitops_base and not gitops_base.get("ref"):
            raise ConfigError(f"{path}: 'gitops_base.ref' is required when gitops_base is set")
        raw["gitops_base"] = {k: str(v) for k, v in gitops_base.items()}
        services = raw.get("services", "all")
        if not (services == "all" or (isinstance(services, list) and all(isinstance(s, str) for s in services))):
            raise ConfigError(f"{path}: 'services' must be 'all' or a list of service names")
        if raw.get("reference_images"):
            ref = Path(raw["reference_images"])
            raw["reference_images"] = ref if ref.is_absolute() else (path.parent / ref).resolve()
        raw["olm_pins"] = {str(k): str(v).removeprefix("v") for k, v in (raw.get("olm_pins") or {}).items()}
        if "bastion_images" in raw and not (
            isinstance(raw["bastion_images"], dict)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in raw["bastion_images"].items())
        ):
            raise ConfigError(f"{path}: 'bastion_images' must map a name to an image reference")
        for op in raw.get("object_patches") or []:
            if not (isinstance(op, dict) and set(op) == {"kind", "name", "patch"} and isinstance(op["patch"], dict)
                    and op["patch"].get("apiVersion")):
                raise ConfigError(f"{path}: each object_patches entry needs kind, name and patch "
                                  "(a mapping with apiVersion)")
        for key in ("flux_version", "helm_version", "kustomize_version", "sops_version", "kube_version",
                    "zarf_version", "tofu_version", "calico_version"):
            if key in raw:
                raw[key] = str(raw[key]).removeprefix("v")
        return cls(**raw)

    def select(self, catalog: list[str]) -> list[str]:
        """Resolve the enabled-service list against the CLI's catalog."""
        if self.services == "all":
            wanted = list(catalog)
        else:
            unknown = sorted(set(self.services) - set(catalog))
            if unknown:
                raise ConfigError(
                    f"services not in openCenter-cli {self.opencenter_cli} catalog: {', '.join(unknown)}"
                )
            wanted = list(self.services)
        return [s for s in wanted if s not in set(self.exclude)]
