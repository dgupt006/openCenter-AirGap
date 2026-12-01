"""Render openCenter platform services offline to discover images and charts.

The air-gap bundle must contain every container image and Helm chart that the
enabled openCenter services pull at runtime. Text-scanning gitops-base misses
most of them (chart defaults such as ``.Chart.AppVersion``, values set by the
cluster overlay, operator ``RELATED_IMAGE_*`` env vars, ...). This module
instead reproduces what Flux does on a live cluster, entirely from local
inputs:

* the cluster GitOps repository rendered by openCenter-cli
  (``opencenter cluster generate --render-only``), and
* a gitops-base checkout at the release tag that CLI pins.

For every Flux ``Kustomization`` it materialises the referenced
``GitRepository`` (including ``spec.include``), decrypts SOPS-encrypted
generator inputs, runs ``kustomize build`` with Flux's settings, and for every
``HelmRelease`` it merges ``valuesFrom`` + ``spec.values`` and runs
``helm template`` (plus ``postRenderers``). Images are collected from the
fully rendered objects.

Network access is only needed for ``helm pull`` (build VM side).
"""

from __future__ import annotations

import base64
import copy
import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from opencenter_build.logging import get_logger

logger = get_logger(__name__)

# Registry-qualified image reference: host[:port]/path[:tag][@sha256:digest]
_IMAGE_RE = re.compile(
    r"^(?P<name>(?:[a-z0-9.-]+\.[a-z]{2,}|localhost)(?::\d+)?/[a-z0-9._/-]+)"
    r"(?::(?P<tag>[A-Za-z0-9_][A-Za-z0-9._-]{0,127}))?"
    r"(?:@(?P<digest>sha256:[a-f0-9]{64}))?$"
)
# Docker Hub shorthand (namespace/name:tag) is only accepted with a tag/digest.
_HUB_RE = re.compile(
    r"^[a-z0-9]+(?:[._-][a-z0-9]+)*/[a-z0-9._-]+(?::[A-Za-z0-9_][A-Za-z0-9._-]{0,127}|@sha256:[a-f0-9]{64})$"
)
_ARG_IMAGE_RE = re.compile(r"^--?[A-Za-z0-9-]+=(?P<ref>\S+)$")
_KUSTOMIZATION_FILES = ("kustomization.yaml", "kustomization.yml", "Kustomization")
_BARE_IMAGE_RE = re.compile(r"^[a-z0-9]+(?:[._-][a-z0-9]+)*:[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
_CLUSTER_SCOPED_KINDS = {
    "Namespace", "CustomResourceDefinition", "ClusterRole", "ClusterRoleBinding",
    "MutatingWebhookConfiguration", "ValidatingWebhookConfiguration", "PriorityClass",
    "StorageClass", "PersistentVolume", "APIService", "ClusterIssuer", "GatewayClass",
    "ClusterPolicy", "ClusterCleanupPolicy", "IngressClass", "RuntimeClass", "CSIDriver",
    "VolumeSnapshotClass", "PodSecurityPolicy", "ClusterServiceVersion",
}


class RenderError(RuntimeError):
    """A service could not be rendered."""


@dataclass(frozen=True)
class ChartRef:
    """A Helm chart that must be shipped in the bundle."""

    name: str
    version: str
    repo_url: str  # https://... or oci://...

    @property
    def is_oci(self) -> bool:
        return self.repo_url.startswith("oci://")


@dataclass
class RenderResult:
    """Everything discovered while rendering the enabled services."""

    images: dict[str, set[str]] = field(default_factory=dict)  # image -> {origin, ...}
    charts: dict[tuple[str, str, str], ChartRef] = field(default_factory=dict)
    kustomizations: list[str] = field(default_factory=list)
    helmreleases: list[str] = field(default_factory=list)
    git_sources: dict[str, str] = field(default_factory=dict)  # name -> url
    helm_sources: dict[str, str] = field(default_factory=dict)  # ns/name -> url
    # ns/name -> Flux Kustomizations that create it. The bastion uses this to
    # attach the air-gap source rewrite to the right Kustomization only.
    helm_source_owners: dict[str, set[str]] = field(default_factory=dict)
    helmrelease_owners: dict[str, set[str]] = field(default_factory=dict)  # ns/name -> Kustomizations
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def add_image(self, image: str, origin: str) -> None:
        self.images.setdefault(normalize_image(image), set()).add(origin)

    def to_lock(self) -> dict[str, Any]:
        return {
            "kustomizations": sorted(self.kustomizations),
            "helmreleases": sorted(self.helmreleases),
            "git_sources": dict(sorted(self.git_sources.items())),
            "helm_sources": dict(sorted(self.helm_sources.items())),
            "helm_source_owners": {k: sorted(v) for k, v in sorted(self.helm_source_owners.items())},
            "helmrelease_owners": {k: sorted(v) for k, v in sorted(self.helmrelease_owners.items())},
            "charts": [
                {"name": c.name, "version": c.version, "repo": c.repo_url}
                for c in sorted(self.charts.values(), key=lambda c: (c.name, c.version))
            ],
            "images": {img: sorted(origins) for img, origins in sorted(self.images.items())},
            "errors": self.errors,
            "warnings": self.warnings,
        }


# --------------------------------------------------------------------------- helpers


def normalize_image(image: str) -> str:
    """Canonicalise Docker Hub shorthand so lists can be compared."""
    image = image.strip()
    first = image.split("/", 1)[0]
    if "/" not in image:
        return f"docker.io/library/{image}"
    if "." not in first and ":" not in first and first != "localhost":
        return f"docker.io/{image}"
    return image


def looks_like_image(value: str) -> bool:
    value = value.strip()
    if not value or len(value) > 512 or any(c.isspace() for c in value) or "{{" in value:
        return False
    match = _IMAGE_RE.match(value)
    if match:
        # Require a tag or digest, or a well-known registry (bare repo => :latest).
        return bool(match.group("tag") or match.group("digest"))
    return bool(_HUB_RE.match(value))


def deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Merge like Helm/Flux values: maps merge recursively, everything else replaces."""
    out = copy.deepcopy(base)
    for key, value in (overlay or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def set_target_path(target_path: str, value: Any) -> dict[str, Any]:
    """Build a nested dict for a Flux ``valuesFrom.targetPath`` (dotted path)."""
    keys = [k for k in re.split(r"(?<!\\)\.", target_path) if k]
    result: dict[str, Any] = {}
    cursor = result
    for key in keys[:-1]:
        cursor = cursor.setdefault(key.replace("\\.", "."), {})
    cursor[keys[-1].replace("\\.", ".")] = value
    return result


def iter_images(obj: Any, origin: str) -> Iterator[tuple[str, str]]:
    """Yield (image, origin) from any rendered Kubernetes object.

    Rules (deliberately conservative to avoid false positives):
    * any mapping key named ``image`` (pod specs, Prometheus/Alertmanager,
      CatalogSource, Keycloak CR, ...);
    * keys ending in ``image`` / ``Image`` / ``_image`` (operator configs such
      as Zalando ``docker_image``);
    * env vars whose name contains ``IMAGE`` (``RELATED_IMAGE_*``);
    * ``--flag=<registry/image:tag>`` container args.
    """
    if isinstance(obj, dict):
        name = obj.get("name")
        if isinstance(name, str) and "IMAGE" in name.upper() and isinstance(obj.get("value"), str):
            if looks_like_image(obj["value"]):
                yield obj["value"], origin
        for key, value in obj.items():
            if isinstance(value, str):
                k = key.lower()
                if (k == "image" or k.endswith("image")) and looks_like_image(value):
                    yield value, origin
                elif k == "image" and _BARE_IMAGE_RE.match(value.strip()):
                    # Pod specs accept Docker Official Images as name:tag.
                    yield value.strip(), origin
            elif key in ("args", "command") and isinstance(value, list):
                for arg in value:
                    if isinstance(arg, str):
                        match = _ARG_IMAGE_RE.match(arg)
                        if match and looks_like_image(match.group("ref")) and "/" in match.group("ref"):
                            yield match.group("ref"), origin
            else:
                yield from iter_images(value, origin)
    elif isinstance(obj, list):
        for item in obj:
            yield from iter_images(item, origin)


def _is_helm_test_hook(doc: dict[str, Any]) -> bool:
    hooks = (doc.get("metadata", {}).get("annotations") or {}).get("helm.sh/hook", "")
    return "test" in hooks


class _K8sLoader(yaml.SafeLoader):
    """SafeLoader that treats YAML 1.1's ``=`` (``!!value``) as a plain string.

    Rendered CRDs (e.g. kube-prometheus-stack) contain enum values of ``=``
    which PyYAML would otherwise reject.
    """


_K8sLoader.add_constructor("tag:yaml.org,2002:value", lambda loader, node: loader.construct_scalar(node))


def _load_docs(text: str) -> list[dict[str, Any]]:
    return [d for d in yaml.load_all(text, Loader=_K8sLoader) if isinstance(d, dict) and d.get("kind")]


# --------------------------------------------------------------------------- renderer


@dataclass
class ServiceRenderer:
    """Render the Flux object graph of a cluster overlay without a cluster.

    Attributes:
        cluster_repo: Root of the cluster GitOps repository (flux-system source).
        overlay_dir: ``applications/overlays/<cluster>`` inside ``cluster_repo``.
        base_repo: gitops-base checkout at the pinned release tag.
        base_repo_url: URL the overlay uses for gitops-base sources.
        work_dir: Scratch directory (materialised sources, chart cache).
        sops_age_key: age key that decrypts the overlay's SOPS files.
        kube_version: Kubernetes version passed to ``helm template``.
    """

    cluster_repo: Path
    overlay_dir: Path
    base_repo: Path
    base_repo_url: str
    work_dir: Path
    sops_age_key: Path | None = None
    kube_version: str = "1.35.4"
    helm_bin: str = "helm"
    kustomize_bin: str = "kustomize"
    sops_bin: str = "sops"

    def __post_init__(self) -> None:
        self._git_sources: dict[str, dict[str, Any]] = {}
        self._materialized: dict[str, Path] = {}
        self._objects: list[tuple[str, dict[str, Any]]] = []  # (kustomization, object)
        self.result = RenderResult()

    # ---- public API

    def render(self) -> RenderResult:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        flux_dir = self.overlay_dir / "services" / "fluxcd"
        kustomizations = [d for d in self._kustomize(flux_dir) if d["kind"] == "Kustomization"]
        if not kustomizations:
            raise RenderError(f"no Flux Kustomizations found under {flux_dir}")

        # flux-system is the cluster repository itself.
        self._git_sources["flux-system"] = {"spec": {"url": "cluster-repo"}}
        # Pass 1: Kustomizations on the cluster repo define the other GitRepositories.
        ordered = sorted(kustomizations, key=lambda k: k["spec"]["sourceRef"]["name"] != "flux-system")
        for ks in ordered:
            self._render_kustomization(ks)

        for ks_name, obj in list(self._objects):
            if obj["kind"] == "HelmRelease":
                self._render_helmrelease(ks_name, obj)
            elif not _is_helm_test_hook(obj):
                for image, origin in iter_images(obj, f"ks/{ks_name}"):
                    self.result.add_image(image, origin)
        return self.result

    def objects_of_kind(self, kind: str) -> list[dict[str, Any]]:
        """Rendered objects of one kind (after ``render()``)."""
        return [obj for _, obj in self._objects if obj["kind"] == kind]

    def owned_objects(self, kind: str) -> list[tuple[str, dict[str, Any]]]:
        """(Flux Kustomization name, object) pairs of one kind (after ``render()``)."""
        return [(ks, obj) for ks, obj in self._objects if obj["kind"] == kind]

    # ---- Flux Kustomization

    def _render_kustomization(self, ks: dict[str, Any]) -> None:
        name = ks["metadata"]["name"]
        spec = ks["spec"]
        src = spec["sourceRef"]
        self.result.kustomizations.append(name)
        if src.get("kind", "GitRepository") != "GitRepository":
            self.result.errors.append(f"ks/{name}: unsupported sourceRef kind {src.get('kind')}")
            return
        try:
            root = self._materialize(src["name"])
            path = (root / spec.get("path", "./").lstrip("./")).resolve()
            if not str(path).startswith(str(root.resolve())):
                raise RenderError(f"path escapes source: {spec.get('path')}")
            docs = self._kustomize(path, generate_missing=True)
        except (RenderError, yaml.YAMLError, OSError) as exc:
            self.result.errors.append(f"ks/{name}: {exc}")
            logger.warning("Kustomization %s failed: %s", name, exc)
            return
        target_ns = spec.get("targetNamespace")
        for doc in docs:
            # Flux's targetNamespace *overrides* the namespace of every
            # namespaced object (cluster-scoped kinds are left alone).
            if target_ns and doc.get("metadata") is not None and doc["kind"] not in _CLUSTER_SCOPED_KINDS:
                doc["metadata"]["namespace"] = target_ns
            self._objects.append((name, doc))
            kind = doc["kind"]
            meta = doc.get("metadata", {})
            if kind == "GitRepository":
                self._git_sources[meta["name"]] = doc
                self.result.git_sources[meta["name"]] = doc["spec"].get("url", "")
            elif kind in ("HelmRepository", "OCIRepository"):
                key = f"{meta.get('namespace', 'default')}/{meta['name']}"
                self.result.helm_sources[key] = doc["spec"].get("url", "")
                self.result.helm_source_owners.setdefault(key, set()).add(name)

    def _materialize(self, source_name: str) -> Path:
        """Copy a GitRepository's content (plus ``spec.include``) into work_dir."""
        if source_name in self._materialized:
            return self._materialized[source_name]
        source = self._git_sources.get(source_name)
        if source is None:
            raise RenderError(f"GitRepository {source_name} not defined (yet)")
        url = source["spec"].get("url", "")
        origin = self._local_checkout(url)
        dest = self.work_dir / "sources" / source_name
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(origin, dest, ignore=shutil.ignore_patterns(".git"), symlinks=True)
        for inc in source["spec"].get("include") or []:
            inc_name = inc["repository"]["name"]
            inc_root = self._materialize(inc_name)
            from_path = inc_root / inc.get("fromPath", "").lstrip("./")
            to_path = dest / inc.get("toPath", inc_name).lstrip("./")
            if to_path.exists():
                shutil.rmtree(to_path)
            shutil.copytree(from_path, to_path, symlinks=True)
        self._decrypt_sops_files(dest)
        self._materialized[source_name] = dest
        return dest

    def _local_checkout(self, url: str) -> Path:
        if url == "cluster-repo":
            return self.cluster_repo

        def norm(u: str) -> str:
            return re.sub(r"(\.git)?/?$", "", re.sub(r"^(ssh://git@|https?://)", "", u)).lower()

        if norm(url) == norm(self.base_repo_url):
            return self.base_repo
        # Anything else is the customer/cluster repository (keycloak-config, olm-config, ...).
        return self.cluster_repo

    def _decrypt_sops_files(self, root: Path) -> None:
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix not in (".yaml", ".yml", ".json", ".env"):
                continue
            try:
                text = path.read_text()
            except (UnicodeDecodeError, OSError):
                continue
            if "ENC[AES256_GCM" not in text or "sops" not in text:
                continue
            if self.sops_age_key is None or shutil.which(self.sops_bin) is None:
                path.write_text(_mask_sops(text))
                continue
            env = {**os.environ, "SOPS_AGE_KEY_FILE": str(self.sops_age_key)}
            proc = subprocess.run(
                [self.sops_bin, "--decrypt", "--in-place", str(path)],
                capture_output=True, text=True, env=env,
            )
            if proc.returncode:
                logger.warning("sops decrypt failed for %s, masking: %s", path, proc.stderr.strip())
                path.write_text(_mask_sops(text))

    def _kustomize(self, path: Path, generate_missing: bool = False) -> list[dict[str, Any]]:
        if not path.is_dir():
            raise RenderError(f"path not found: {path}")
        if generate_missing and not any((path / f).exists() for f in _KUSTOMIZATION_FILES):
            _write_generated_kustomization(path)
        proc = subprocess.run(
            [self.kustomize_bin, "build", "--load-restrictor", "LoadRestrictionsNone", str(path)],
            capture_output=True, text=True,
        )
        if proc.returncode:
            raise RenderError((proc.stderr.strip().splitlines() or ["kustomize failed"])[-1])
        return _load_docs(proc.stdout)

    # ---- HelmRelease

    def _find(self, kind: str, namespace: str, name: str) -> dict[str, Any] | None:
        for _, obj in self._objects:
            meta = obj.get("metadata", {})
            if obj["kind"] == kind and meta.get("name") == name and meta.get("namespace", namespace) == namespace:
                return obj
        return None

    def _render_helmrelease(self, ks_name: str, hr: dict[str, Any]) -> None:
        meta, spec = hr["metadata"], hr["spec"]
        ns = meta.get("namespace", "default")
        hr_id = f"{ns}/{meta['name']}"
        self.result.helmreleases.append(hr_id)
        self.result.helmrelease_owners.setdefault(hr_id, set()).add(ks_name)
        try:
            chart = self._resolve_chart(hr)
            values = self._merge_values(hr)
            rendered = self._helm_template(hr, chart, values)
        except (RenderError, yaml.YAMLError, KeyError, subprocess.TimeoutExpired) as exc:
            self.result.errors.append(f"hr/{hr_id}: {exc}")
            logger.warning("HelmRelease %s failed: %s", hr_id, exc)
            return
        self.result.charts[(chart.repo_url, chart.name, chart.version)] = chart
        for doc in rendered:
            if not _is_helm_test_hook(doc):
                for image, _ in iter_images(doc, ""):
                    self.result.add_image(image, f"hr/{hr_id}")

    def _resolve_chart(self, hr: dict[str, Any]) -> ChartRef:
        meta, spec = hr["metadata"], hr["spec"]
        ns = meta.get("namespace", "default")
        if "chartRef" in spec:
            ref = spec["chartRef"]
            src = self._find(ref.get("kind", "OCIRepository"), ref.get("namespace", ns), ref["name"])
            if src is None:
                raise RenderError(f"chartRef {ref} not found")
            url = src["spec"]["url"]
            tag = (src["spec"].get("ref") or {}).get("tag", "")
            name = url.rstrip("/").rsplit("/", 1)[-1]
            return ChartRef(name=name, version=tag, repo_url=url.rsplit("/", 1)[0])
        cspec = spec["chart"]["spec"]
        src_ref = cspec["sourceRef"]
        kind = src_ref.get("kind", "HelmRepository")
        src = self._find(kind, src_ref.get("namespace", ns), src_ref["name"])
        if src is None:
            raise RenderError(f"{kind} {src_ref.get('namespace', ns)}/{src_ref['name']} not found")
        url = src["spec"]["url"]
        if kind == "HelmRepository" and (src["spec"].get("type") == "oci" or url.startswith("oci://")):
            url = url if url.startswith("oci://") else f"oci://{url}"
        elif kind != "HelmRepository":
            raise RenderError(f"chart source kind {kind} not supported")
        version = str(cspec.get("version", "") or "")
        resolved = self._pull_chart(cspec["chart"], version, url)
        return ChartRef(name=cspec["chart"], version=resolved, repo_url=url)

    def _merge_values(self, hr: dict[str, Any]) -> dict[str, Any]:
        ns = hr["metadata"].get("namespace", "default")
        values: dict[str, Any] = {}
        for ref in hr["spec"].get("valuesFrom") or []:
            obj = self._find(ref["kind"], ns, ref["name"])
            if obj is None:
                if ref.get("optional"):
                    continue
                raise RenderError(f"valuesFrom {ref['kind']}/{ref['name']} not found")
            key = ref.get("valuesKey", "values.yaml")
            raw = _object_data(obj).get(key)
            if raw is None:
                if ref.get("optional"):
                    continue
                raise RenderError(f"valuesFrom {ref['kind']}/{ref['name']} has no key {key}")
            if ref.get("targetPath"):
                values = deep_merge(values, set_target_path(ref["targetPath"], raw))
                continue
            # Flux (sigs.k8s.io/yaml) only reads the first YAML document of a
            # values payload; mirror that and flag anything that gets dropped.
            docs = [d for d in yaml.safe_load_all(raw)]
            if len([d for d in docs if d]) > 1:
                self.result.warnings.append(
                    f"hr/{ns}/{hr['metadata']['name']}: valuesFrom {ref['kind']}/{ref['name']}"
                    f" key {key} has {len(docs)} YAML documents; Flux ignores all but the first"
                )
            values = deep_merge(values, next((d for d in docs if d is not None), None) or {})
        return deep_merge(values, hr["spec"].get("values") or {})

    def _chart_cache(self, name: str, version: str, url: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{url}_{name}_{version or 'latest'}")
        return self.work_dir / "charts" / safe

    def _pull_chart(self, name: str, version: str, url: str) -> str:
        """``helm pull`` into the cache; return the concrete chart version."""
        cache = self._chart_cache(name, version, url)
        if not list(cache.glob("*.tgz")):
            cache.mkdir(parents=True, exist_ok=True)
            cmd = [self.helm_bin, "pull"]
            cmd += [f"{url.rstrip('/')}/{name}"] if url.startswith("oci://") else [name, "--repo", url]
            if version:
                cmd += ["--version", version]
            cmd += ["--destination", str(cache)]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            if proc.returncode:
                raise RenderError(f"helm pull {name} {version}: {proc.stderr.strip()[-300:]}")
        tgz = sorted(cache.glob("*.tgz"))[-1]
        match = re.match(rf"^{re.escape(name)}-(.+)\.tgz$", tgz.name)
        return match.group(1) if match else version

    def _helm_template(self, hr: dict[str, Any], chart: ChartRef, values: dict[str, Any]) -> list[dict[str, Any]]:
        meta, spec = hr["metadata"], hr["spec"]
        ns = spec.get("targetNamespace") or meta.get("namespace", "default")
        release = spec.get("releaseName") or (
            f"{spec['targetNamespace']}-{meta['name']}" if spec.get("targetNamespace") else meta["name"]
        )
        tgz = sorted(self._chart_cache(chart.name, chart.version, chart.repo_url).glob("*.tgz"))
        if not tgz:
            tgz = sorted(self._chart_cache(chart.name, "", chart.repo_url).glob("*.tgz"))
        hr_dir = self.work_dir / "helmreleases" / f"{ns}_{meta['name']}"
        hr_dir.mkdir(parents=True, exist_ok=True)
        values_file = hr_dir / "values.yaml"
        values_file.write_text(yaml.safe_dump(values, sort_keys=False))
        cmd = [
            self.helm_bin, "template", release, str(tgz[-1]),
            "--namespace", ns, "--values", str(values_file),
            "--kube-version", self.kube_version, "--include-crds",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if proc.returncode:
            raise RenderError(f"helm template: {proc.stderr.strip()[-400:]}")
        rendered = proc.stdout
        post = [p["kustomize"] for p in spec.get("postRenderers") or [] if "kustomize" in p]
        if post:
            rendered = self._post_render(hr_dir, rendered, post)
        return _load_docs(rendered)

    def _post_render(self, hr_dir: Path, rendered: str, post: list[dict[str, Any]]) -> str:
        (hr_dir / "rendered.yaml").write_text(rendered)
        kust: dict[str, Any] = {"apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization",
                                "resources": ["rendered.yaml"]}
        for p in post:
            if p.get("patches"):
                kust.setdefault("patches", []).extend(p["patches"])
            if p.get("images"):
                kust.setdefault("images", []).extend(p["images"])
        (hr_dir / "kustomization.yaml").write_text(yaml.safe_dump(kust, sort_keys=False))
        proc = subprocess.run([self.kustomize_bin, "build", str(hr_dir)], capture_output=True, text=True)
        if proc.returncode:
            raise RenderError(f"postRenderers: {proc.stderr.strip()[-300:]}")
        return proc.stdout


# --------------------------------------------------------------------------- module helpers


def _object_data(obj: dict[str, Any]) -> dict[str, str]:
    data: dict[str, str] = {}
    if obj["kind"] == "Secret":
        for key, value in (obj.get("data") or {}).items():
            try:
                data[key] = base64.b64decode(value).decode()
            except (ValueError, UnicodeDecodeError):
                continue
        data.update({k: str(v) for k, v in (obj.get("stringData") or {}).items()})
    else:
        data.update({k: str(v) for k, v in (obj.get("data") or {}).items()})
    return data


_SOPS_VALUE_RE = re.compile(r"ENC\[AES256_GCM,data:[^,\]]*,iv:[^,\]]*,tag:[^,\]]*,type:(\w+)\]")


def _mask_sops(text: str) -> str:
    """Replace SOPS ciphertext with typed placeholders (no key available).

    Secret values never influence image selection, but typed values (bool/int)
    must stay valid YAML of the right type.
    """
    placeholders = {"bool": "false", "int": "0", "float": "0.0", "str": "placeholder"}
    masked = _SOPS_VALUE_RE.sub(lambda m: placeholders.get(m.group(1), "placeholder"), text)
    # Drop the sops metadata block so kustomize/helm see plain YAML.
    return re.sub(r"(?ms)^sops:\n(?:[ \t]+.*\n?)*", "", masked)


def _write_generated_kustomization(path: Path) -> None:
    """Mirror kustomize-controller: include every manifest when no kustomization exists."""
    resources = []
    for f in sorted(path.rglob("*")):
        if f.suffix not in (".yaml", ".yml") or not f.is_file():
            continue
        try:
            docs = list(yaml.safe_load_all(f.read_text()))
        except yaml.YAMLError:
            continue
        if any(isinstance(d, dict) and d.get("apiVersion") and d.get("kind") for d in docs):
            resources.append(str(f.relative_to(path)))
    (path / "kustomization.yaml").write_text(
        yaml.safe_dump({"apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization",
                        "resources": resources}, sort_keys=False)
    )


def compare_with_reference(found: Iterable[str], reference: Iterable[str]) -> tuple[list[str], list[str]]:
    """Return (missing_from_found, extra_in_found) after normalisation (digests ignored)."""

    def key(img: str) -> str:
        return normalize_image(img).split("@", 1)[0]

    found_keys = {key(i) for i in found}
    ref_keys = {key(i) for i in reference if i.strip()}
    return sorted(ref_keys - found_keys), sorted(found_keys - ref_keys)


def main(argv: list[str] | None = None) -> int:
    """Developer entry point: python -m opencenter_build.service_render ..."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cluster-repo", type=Path, required=True)
    parser.add_argument("--overlay-dir", type=Path, required=True)
    parser.add_argument("--base-repo", type=Path, required=True)
    parser.add_argument("--base-repo-url", required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--sops-age-key", type=Path)
    parser.add_argument("--reference", type=Path, help="reference image list to compare against")
    parser.add_argument("--lock", type=Path, help="write services lock JSON here")
    parser.add_argument("--flux-bin", help="Flux CLI used for bootstrap (adds controller images)")
    parser.add_argument("--extra-image", action="append", default=[], help="runtime-only image (repeatable)")
    parser.add_argument("--no-olm", action="store_true", help="do not resolve OLM Subscription images")
    parser.add_argument("--olm-pin", action="append", default=[], metavar="PKG=VERSION",
                        help="pin an OLM operator version (repeatable)")
    args = parser.parse_args(argv)

    renderer = ServiceRenderer(
        cluster_repo=args.cluster_repo, overlay_dir=args.overlay_dir, base_repo=args.base_repo,
        base_repo_url=args.base_repo_url, work_dir=args.work_dir, sops_age_key=args.sops_age_key,
    )
    result = renderer.render()

    from opencenter_build import runtime_images

    if args.flux_bin:
        for image in runtime_images.flux_install_images(args.flux_bin):
            result.add_image(image, f"flux/{runtime_images.flux_version(args.flux_bin)}")
    if not args.no_olm:
        olm, warnings = runtime_images.olm_subscription_images(
            renderer.objects_of_kind("Subscription"), renderer.objects_of_kind("CatalogSource"),
            pins=dict(p.split("=", 1) for p in args.olm_pin),
        )
        for image, origin in olm.items():
            result.add_image(image, origin)
        result.warnings.extend(warnings)
    for image in args.extra_image:
        result.add_image(image, "profile/extra_images")
    lock = result.to_lock()
    if args.lock:
        args.lock.write_text(json.dumps(lock, indent=2) + "\n")
    print(f"kustomizations={len(result.kustomizations)} helmreleases={len(result.helmreleases)} "
          f"charts={len(result.charts)} images={len(result.images)} errors={len(result.errors)}")
    for err in result.errors:
        print("ERROR", err)
    for warn in result.warnings:
        print("WARN ", warn)
    if args.reference:
        missing, extra = compare_with_reference(result.images, args.reference.read_text().splitlines())
        print(f"reference: missing={len(missing)} extra={len(extra)}")
        for img in missing:
            print("MISSING", img)
        for img in extra:
            print("EXTRA  ", img)
        return 1 if missing or result.errors else 0
    return 1 if result.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
