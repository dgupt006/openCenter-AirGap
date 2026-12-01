"""Build-time (connected) resolution of the openCenter services bundle.

Given a :class:`~opencenter_build.profile.BuildProfile` this module:

1. downloads the official openCenter-cli and Flux release binaries and
   verifies them against the published checksums;
2. generates a throwaway cluster config with that CLI, enables the selected
   services, fills build-time placeholders (no customer values) and renders
   the GitOps overlay (``cluster generate --render-only``);
3. clones gitops-base at the release tag the CLI pins and verifies the commit;
4. renders every Flux Kustomization/HelmRelease offline for each storage
   variant (:mod:`opencenter_build.service_render`), adds runtime-only images
   (:mod:`opencenter_build.runtime_images`) and pins floating tags by digest;
5. writes ``build/services.lock.json``: bundled services, charts and images.

The bastion later validates a site's enabled services against that lock.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from opencenter_build.logging import get_logger
from opencenter_build.profile import BuildProfile
from opencenter_build import runtime_images
from opencenter_build.service_render import (
    RenderResult,
    ServiceRenderer,
    compare_with_reference,
    normalize_image,
)

logger = get_logger(__name__)

LOCK_SCHEMA_VERSION = 1
_CLUSTER = "airgap-render"
_ORG = "airgap"
_DUMMY_SECRET = "build-time-placeholder-0000"
_S3 = {
    "storage_type": "s3",
    "s3_endpoint": "https://s3.placeholder.invalid",
    "s3_region": "placeholder",
    "s3_credential_id": "placeholder",
    "s3_force_path_style": True,
}
#: Build-time placeholders for service fields the CLI requires before it will
#: render. They never reach a site: the bastion renders from site values.
_SERVICE_PLACEHOLDERS: dict[str, dict[str, Any]] = {
    "harbor": {"storage_type": "s3", "s3_endpoint": _S3["s3_endpoint"], "s3_region": "placeholder",
               "s3_bucket": "harbor"},
    "etcd-backup": {"storage_type": "s3", "s3_endpoint": _S3["s3_endpoint"], "s3_host": "s3.placeholder.invalid",
                    "s3_bucket_name": "etcd-backup", "s3_region": "placeholder", "s3_credential_id": "placeholder"},
    "loki": {**_S3, "bucket_name": "loki"},
    "tempo": {**_S3, "bucket_name": "tempo"},
    "mimir": {**_S3, "bucket_name": "mimir", "ruler_bucket_name": "mimir-ruler",
              "alertmanager_bucket_name": "mimir-alertmanager"},
    "velero": {**_S3, "backup_bucket": "velero", "region": "placeholder"},
}


class ServiceBundleError(RuntimeError):
    """The services bundle could not be resolved."""


# --------------------------------------------------------------------------- downloads


def _host_platform() -> tuple[str, str]:
    system = platform.system().lower()
    machine = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(
        platform.machine().lower(), platform.machine().lower()
    )
    return system, machine


def _download(url: str, dest: Path, attempts: int = 3) -> Path:
    """Download with retries; a partial file never replaces ``dest``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(url, timeout=300) as resp, tmp.open("wb") as out:  # noqa: S310
                shutil.copyfileobj(resp, out)
            tmp.replace(dest)
            return dest
        except urllib.error.HTTPError as exc:
            tmp.unlink(missing_ok=True)
            if exc.code == 404:
                raise ServiceBundleError(f"not found: {url}") from exc
            last = exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            tmp.unlink(missing_ok=True)
            last = exc
        logger.warning("download attempt %d/%d failed for %s: %s", attempt, attempts, url, last)
    raise ServiceBundleError(f"download failed after {attempts} attempts: {url}: {last}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify(path: Path, checksums: Path) -> str:
    expected = None
    for line in checksums.read_text().splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == path.name:
            expected = parts[0]
    if expected is None:
        raise ServiceBundleError(f"{path.name} not listed in {checksums.name}")
    actual = _sha256(path)
    if actual != expected:
        raise ServiceBundleError(f"checksum mismatch for {path.name}: {actual} != {expected}")
    return actual


_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


@dataclass(frozen=True)
class GitRef:
    """A git ref resolved to the exact commit the bundle is built from."""

    url: str
    ref: str
    kind: str  # "tag" | "branch" | "commit"
    commit: str

    def as_lock(self) -> dict[str, str]:
        return {"url": self.url, "ref": self.ref, "kind": self.kind, "commit": self.commit}


def resolve_git_ref(url: str, ref: str) -> GitRef:
    """Resolve a tag, branch or full commit SHA (a tag wins over a same-named branch)."""
    if not ref:
        raise ServiceBundleError(f"no ref given for {url}")
    if _SHA_RE.match(ref):
        return GitRef(url, ref, "commit", ref)
    out = _run(["git", "ls-remote", url, f"refs/tags/{ref}", f"refs/tags/{ref}^{{}}", f"refs/heads/{ref}"])
    refs = {parts[1]: parts[0] for parts in (line.split() for line in out.splitlines()) if len(parts) == 2}
    if f"refs/tags/{ref}" in refs:
        return GitRef(url, ref, "tag", refs.get(f"refs/tags/{ref}^{{}}") or refs[f"refs/tags/{ref}"])
    if f"refs/heads/{ref}" in refs:
        return GitRef(url, ref, "branch", refs[f"refs/heads/{ref}"])
    raise ServiceBundleError(f"{ref!r} is not a tag, branch or full commit SHA of {url}")


def checkout_git_ref(gref: GitRef, dest: Path) -> None:
    """Shallow checkout of exactly ``gref.commit`` (fails if a branch moved meanwhile)."""
    if dest.exists():
        shutil.rmtree(dest)
    if gref.kind == "commit":
        dest.mkdir(parents=True)
        _run(["git", "init", "--quiet", str(dest)])
        _run(["git", "-C", str(dest), "fetch", "--quiet", "--depth", "1", gref.url, gref.commit])
        _run(["git", "-C", str(dest), "-c", "advice.detachedHead=false", "checkout", "--quiet", "FETCH_HEAD"])
    else:
        _run(["git", "-c", "advice.detachedHead=false", "clone", "--quiet", "--depth", "1",
              "--branch", gref.ref, gref.url, str(dest)])
    actual = _run(["git", "-C", str(dest), "rev-parse", "HEAD"]).strip()
    if actual != gref.commit:
        raise ServiceBundleError(
            f"{gref.url} {gref.kind} {gref.ref}: cloned {actual}, ref points to {gref.commit}"
            + (" (branch moved during the build; re-run)" if gref.kind == "branch" else "")
        )


def _release_exists(profile: BuildProfile, tag: str) -> bool:
    url = f"https://github.com/{profile.cli_repo}/releases/download/{tag}/checksums.txt"
    request = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(request, timeout=60):  # noqa: S310 (https only)
            return True
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def build_opencenter_cli(gref: GitRef, src: Path, out_dir: Path, targets: list[tuple[str, str]]) -> dict[tuple[str, str], Path]:
    """Build openCenter-cli from source with the release workflow's recipe.

    Same flags as ``.github/workflows/release.yml`` (``go build -trimpath`` and
    the ``-X main.*`` ldflags); the build date is the commit date so builds of
    the same commit are reproducible.
    """
    go = shutil.which("go")
    if go is None:
        raise ServiceBundleError(
            f"openCenter-cli {gref.kind} {gref.ref!r} has no release binaries; building it needs Go on PATH"
        )
    checkout_git_ref(gref, src)
    # The CLI appends the short commit itself ("main-e92211d").
    version = gref.ref if gref.kind != "commit" else "0.0.0-dev"
    label = f"{gref.ref if gref.kind != 'commit' else 'commit'}-{gref.commit[:12]}"
    build_date = _run(["git", "-C", str(src), "log", "-1", "--format=%cd",
                       "--date=format-local:%Y-%m-%dT%H:%M:%SZ"]).strip()
    ldflags = " ".join([
        f"-X main.version={version}",
        f"-X main.gitCommit={gref.commit}",
        f"-X main.gitBranch={gref.ref if gref.kind == 'branch' else 'HEAD'}",
        f"-X main.gitTag={gref.ref if gref.kind == 'tag' else ''}",
        f"-X main.buildDate={build_date}",
    ])
    outputs: dict[tuple[str, str], Path] = {}
    for os_name, arch in targets:
        out = out_dir / f"opencenter-{label}-{os_name}-{arch}"
        env = {**os.environ, "GOOS": os_name, "GOARCH": arch, "TZ": "UTC"}
        proc = subprocess.run([go, "build", "-trimpath", "-ldflags", ldflags, "-o", str(out)],
                              cwd=src, env=env, capture_output=True, text=True, timeout=1800)
        if proc.returncode:
            raise ServiceBundleError(f"go build {os_name}/{arch} failed: {proc.stderr.strip()[-500:]}")
        outputs[(os_name, arch)] = out
    return outputs


def acquire_opencenter_cli(profile: BuildProfile, tools: Path, host: tuple[str, str]) -> tuple[Path, Path, dict[str, Any]]:
    """Return (host binary, linux target binary, lock info) for ``profile.opencenter_cli``."""
    url = f"https://github.com/{profile.cli_repo}.git"
    gref = resolve_git_ref(url, profile.opencenter_cli)
    target = ("linux", profile.arch)
    if gref.kind == "tag" and _release_exists(profile, gref.ref):
        host_bin, _ = fetch_opencenter_cli(profile, tools, *host)
        target_bin, sha = fetch_opencenter_cli(profile, tools, *target)
        source = "release"
    else:
        built = build_opencenter_cli(gref, tools / "src" / "openCenter-cli", tools, list({host, target}))
        host_bin, target_bin = built[host], built[target]
        sha = _sha256(target_bin)
        source = "source-build"
    info = {**gref.as_lock(), "version": profile.opencenter_cli, "source": source, "linux_binary_sha256": sha}
    return host_bin, target_bin, info


def fetch_opencenter_cli(profile: BuildProfile, dest_dir: Path, os_name: str, arch: str) -> tuple[Path, str]:
    """Download and verify an official openCenter-cli release binary."""
    tag = profile.opencenter_cli
    name = f"opencenter-{tag}-{os_name}-{arch}"
    base = f"https://github.com/{profile.cli_repo}/releases/download/{tag}"
    binary = dest_dir / name
    sums = dest_dir / f"opencenter-{tag}-checksums.txt"
    if not sums.exists():
        _download(f"{base}/checksums.txt", sums)
    if not binary.exists():
        _download(f"{base}/{name}", binary)
    digest = _verify(binary, sums)
    binary.chmod(0o755)
    return binary, digest


#: Upstream release layout of each tool: artifact, checksum file, and the
#: member to extract (None = the artifact is the binary itself).
TOOL_SPECS: dict[str, dict[str, str | None]] = {
    "flux": {
        "url": "https://github.com/fluxcd/flux2/releases/download/v{v}/flux_{v}_{os}_{arch}.tar.gz",
        "sums": "https://github.com/fluxcd/flux2/releases/download/v{v}/flux_{v}_checksums.txt",
        "member": "flux",
    },
    "helm": {
        "url": "https://get.helm.sh/helm-v{v}-{os}-{arch}.tar.gz",
        "sums": "https://get.helm.sh/helm-v{v}-{os}-{arch}.tar.gz.sha256sum",
        "member": "{os}-{arch}/helm",
    },
    "kustomize": {
        "url": "https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2Fv{v}/kustomize_v{v}_{os}_{arch}.tar.gz",
        "sums": "https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2Fv{v}/checksums.txt",
        "member": "kustomize",
    },
    "sops": {
        "url": "https://github.com/getsops/sops/releases/download/v{v}/sops-v{v}.{os}.{arch}",
        "sums": "https://github.com/getsops/sops/releases/download/v{v}/sops-v{v}.checksums.txt",
        "member": None,
    },
    "tofu": {
        "url": "https://github.com/opentofu/opentofu/releases/download/v{v}/tofu_{v}_{os}_{arch}.tar.gz",
        "sums": "https://github.com/opentofu/opentofu/releases/download/v{v}/tofu_{v}_SHA256SUMS",
        "member": "tofu",
    },
    "zarf": {
        "url": "https://github.com/zarf-dev/zarf/releases/download/v{v}/zarf_v{v}_{OS}_{arch}",
        "sums": "https://github.com/zarf-dev/zarf/releases/download/v{v}/checksums.txt",
        "member": None,
    },
}


def fetch_zarf_init(version: str, arch: str, dest_dir: Path) -> tuple[Path, str]:
    """Download and verify the Zarf init package matching the bundled Zarf CLI."""
    base = f"https://github.com/zarf-dev/zarf/releases/download/v{version}"
    package = dest_dir / f"zarf-init-{arch}-v{version}.tar.zst"
    sums = dest_dir / f"zarf-{version}-checksums.txt"
    if not sums.exists():
        _download(f"{base}/checksums.txt", sums)
    if not package.exists():
        _download(f"{base}/{package.name}", package)
    return package, _verify(package, sums)


def chart_repo_key(url: str) -> str:
    """Stable OCI repository path segment for a chart source URL.

    ``https://charts.jetstack.io`` -> ``charts-jetstack-io``;
    ``oci://docker.io/envoyproxy`` -> ``docker-io-envoyproxy``.
    """
    stripped = re.sub(r"^[a-z]+://", "", url.strip().lower()).rstrip("/")
    return re.sub(r"[^a-z0-9]+", "-", stripped).strip("-")


def collect_charts(charts: list[dict[str, str]], cache: Path, dest: Path) -> list[dict[str, str]]:
    """Copy rendered charts into ``dest/<repo-key>/<chart>-<version>.tgz``.

    Returns the lock entries extended with ``file`` (relative to ``dest``) and
    ``oci_repository`` (``charts/<repo-key>``), where the deploy step pushes
    the chart so Flux can pull it as an OCI HelmRepository.
    """
    out: list[dict[str, str]] = []
    for chart in charts:
        key = chart_repo_key(chart["repo"])
        filename = f"{chart['name']}-{chart['version']}.tgz"
        matches = sorted(cache.rglob(filename))
        if not matches:
            raise ServiceBundleError(f"chart {filename} from {chart['repo']} not found in {cache}")
        target = dest / key / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(matches[0], target)
        out.append({**chart, "file": f"{key}/{filename}", "oci_repository": f"charts/{key}",
                    "sha256": _sha256(target)})
    return out


def export_bastion_images(images: dict[str, str], zarf: Path, dest: Path) -> list[dict[str, str]]:
    """Pin each bastion image by digest and save it as an image tarball."""
    dest.mkdir(parents=True, exist_ok=True)
    out: list[dict[str, str]] = []
    for name, ref in sorted(images.items()):
        digest = _run([str(zarf), "tools", "registry", "digest", ref]).strip().splitlines()[-1]
        if not digest.startswith("sha256:"):
            raise ServiceBundleError(f"unexpected digest for {ref}: {digest}")
        tarball = dest / f"{name}.tar"
        if tarball.exists():
            tarball.unlink()
        tag_ref = ref.split("@", 1)[0]
        # Legacy tarballs are keyed by tag (nerdctl load needs one). Export by
        # tag and confirm the tag still resolves to the pinned digest.
        _run([str(zarf), "tools", "registry", "pull", tag_ref, str(tarball), "--format", "tarball"])
        after = _run([str(zarf), "tools", "registry", "digest", tag_ref]).strip().splitlines()[-1]
        if after != digest:
            raise ServiceBundleError(f"{tag_ref} moved from {digest} to {after} during export; re-run")
        out.append({"name": name, "image": ref, "digest": digest, "file": tarball.name,
                    "sha256": _sha256(tarball)})
    return out


def fetch_tool(name: str, version: str, dest_dir: Path, os_name: str, arch: str) -> tuple[Path, str]:
    """Download a pinned tool release, verify its checksum, return (binary, sha256).

    The sha256 is that of the published artifact (archive or binary).
    """
    spec = TOOL_SPECS[name]
    fmt = {"v": version, "os": os_name, "OS": os_name.capitalize(), "arch": arch}
    url = str(spec["url"]).format(**fmt)
    artifact = dest_dir / url.rsplit("/", 1)[-1].replace("%2F", "_")
    sums = dest_dir / f"{name}-{version}-{os_name}-{arch}.sums"
    if not sums.exists():
        _download(str(spec["sums"]).format(**fmt), sums)
    if not artifact.exists():
        _download(url, artifact)
    # Checksum files list the upstream artifact name (kustomize: no URL-encoding).
    expected_name = url.rsplit("/", 1)[-1]
    if artifact.name != expected_name:
        verify_copy = dest_dir / expected_name
        if not verify_copy.exists():
            shutil.copy2(artifact, verify_copy)
        digest = _verify(verify_copy, sums)
    else:
        digest = _verify(artifact, sums)
    out = dest_dir / f"{name}-{version}-{os_name}-{arch}"
    if not out.exists():
        member = spec["member"]
        if member is None:
            shutil.copy2(artifact, out)
        else:
            with tarfile.open(artifact) as tar:
                src = tar.extractfile(tar.getmember(str(member).format(**fmt)))
                if src is None:
                    raise ServiceBundleError(f"{member} missing from {artifact.name}")
                with src, out.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
        out.chmod(0o755)
    return out, digest


def fetch_flux_cli(version: str, dest_dir: Path, os_name: str, arch: str) -> tuple[Path, str]:
    """Download and verify the Flux CLI used for ``flux bootstrap``."""
    return fetch_tool("flux", version, dest_dir, os_name, arch)


# --------------------------------------------------------------------------- cluster config


def _replace_changeme(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _replace_changeme(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_replace_changeme(v) for v in obj]
    return _DUMMY_SECRET if obj == "CHANGEME" else obj


def prepare_render_config(config: dict[str, Any], enabled: list[str], variant: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Return a copy of a ``cluster init`` config ready for ``--render-only``."""
    cfg = _replace_changeme(copy.deepcopy(config))
    services = cfg["opencenter"]["services"]
    for name, svc in services.items():
        svc["enabled"] = name in enabled
        if name in enabled and name in _SERVICE_PLACEHOLDERS:
            svc.update(copy.deepcopy(_SERVICE_PLACEHOLDERS[name]))
        if name in variant:
            svc.update(copy.deepcopy(variant[name]))
    return cfg


@dataclass
class RenderedCluster:
    config_dir: Path
    cluster_repo: Path
    overlay_dir: Path
    age_key: Path
    base_repo_url: str
    base_repo_release: str
    catalog: list[str]


def tools_env(bin_dir: Path | None) -> dict[str, str] | None:
    """Environment with the pinned tools first on PATH.

    openCenter-cli shells out to ``sops`` (overlay encryption), so the CLI must
    find the pinned binary rather than whatever the host has installed.
    """
    if bin_dir is None:
        return None
    return {**os.environ, "PATH": f"{bin_dir.resolve()}{os.pathsep}{os.environ.get('PATH', '')}"}


def render_cluster(cli: Path, work: Path, profile: BuildProfile, enabled: list[str] | None,
                   variant: dict[str, dict[str, Any]], base_override: GitRef | None = None,
                   bin_dir: Path | None = None) -> RenderedCluster:
    """``cluster init`` + placeholders + ``cluster generate --render-only``.

    ``base_override`` replaces the gitops-base URL/ref the CLI pins.
    ``bin_dir`` holds the pinned tools (sops, helm, ...) the CLI may call.
    """
    env = tools_env(bin_dir)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    _run([str(cli), "--config-dir", str(work), "cluster", "init", _CLUSTER, "--org", _ORG,
          "--type", profile.provider, "--region", profile.region], env=env)
    cfg_path = work / "clusters" / "blueprints" / _ORG / _CLUSTER / f"{_CLUSTER}-config.yaml"
    config = yaml.safe_load(cfg_path.read_text())
    catalog = sorted(config["opencenter"]["services"])
    selected = enabled if enabled is not None else profile.select(catalog)
    if base_override is not None:
        base_cfg: dict[str, str] = {"url": base_override.url}
        # The CLI config knows release (tag) or branch; a pinned commit is
        # rendered as a release ref and resolved to the commit by the lock.
        base_cfg["branch" if base_override.kind == "branch" else "release"] = base_override.ref
        config["opencenter"]["gitops"]["base_repo"] = base_cfg
    cfg_path.write_text(yaml.safe_dump(prepare_render_config(config, selected, variant), sort_keys=False))
    _run([str(cli), "--config-dir", str(work), "cluster", "generate", f"{_ORG}/{_CLUSTER}",
          "--render-only", "--skip-validation"], env=env)
    base = config["opencenter"]["gitops"]["base_repo"]
    cluster_repo = work / "clusters" / "gitops" / _ORG
    return RenderedCluster(
        config_dir=work,
        cluster_repo=cluster_repo,
        overlay_dir=cluster_repo / "applications" / "overlays" / _CLUSTER,
        age_key=work / "clusters" / "secrets" / _ORG / _CLUSTER / "age" / "keys" / f"{_CLUSTER}-key.txt",
        base_repo_url=base["url"],
        base_repo_release=base.get("release") or base.get("branch") or "",
        catalog=catalog,
    )


def clone_gitops_base(url: str, ref: str, dest: Path) -> GitRef:
    """Fresh checkout of gitops-base at a tag, branch or commit; return the verified ref."""
    if not ref:
        raise ServiceBundleError("openCenter-cli does not pin a gitops-base release or branch")
    gref = resolve_git_ref(url, ref)
    checkout_git_ref(gref, dest)
    return gref


# --------------------------------------------------------------------------- digests


def _digest_tool() -> list[str] | None:
    if shutil.which("zarf"):
        return ["zarf", "tools", "registry", "digest"]
    if shutil.which("crane"):
        return ["crane", "digest"]
    return None


def is_floating(image: str) -> bool:
    if "@sha256:" in image:
        return False
    last = image.rsplit("/", 1)[-1]
    return ":" not in last or last.rsplit(":", 1)[1] == "latest"


def pin_floating_images(images: dict[str, set[str]]) -> tuple[dict[str, set[str]], dict[str, str]]:
    """Replace floating references with ``ref@sha256:...``; return (images, pins)."""
    floating = sorted(i for i in images if is_floating(i))
    if not floating:
        return images, {}
    tool = _digest_tool()
    if tool is None:
        raise ServiceBundleError(
            "floating image tags need a digest tool (zarf or crane on PATH): " + ", ".join(floating)
        )
    pins: dict[str, str] = {}
    out = {k: set(v) for k, v in images.items() if k not in floating}
    for ref in floating:
        digest = _run([*tool, ref]).strip().splitlines()[-1]
        if not digest.startswith("sha256:"):
            raise ServiceBundleError(f"unexpected digest for {ref}: {digest}")
        pinned = f"{ref}@{digest}"
        pins[ref] = pinned
        out.setdefault(pinned, set()).update(images[ref])
    return out, pins


# --------------------------------------------------------------------------- orchestration


def _run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, timeout=1800, env=env)
    if proc.returncode:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-5:]
        raise ServiceBundleError(f"{Path(cmd[0]).name} {' '.join(cmd[1:4])}...: " + " | ".join(tail))
    return proc.stdout


def build_services_lock(profile: BuildProfile, build_dir: Path = Path("build/services")) -> dict[str, Any]:
    """Resolve everything the selected services need; write and return the lock."""
    build_dir.mkdir(parents=True, exist_ok=True)
    tools = build_dir / "tools"
    host_os, host_arch = _host_platform()

    cli, target_cli, cli_info = acquire_opencenter_cli(profile, tools, (host_os, host_arch))
    versions = {"flux": profile.flux_version, "helm": profile.helm_version,
                "kustomize": profile.kustomize_version, "sops": profile.sops_version,
                "zarf": profile.zarf_version, "tofu": profile.tofu_version}
    host_tools: dict[str, Path] = {}
    bundled_tools: dict[str, dict[str, str]] = {}
    bin_dir = tools / "bin"  # pinned host tools under their plain names, first on PATH
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, version in versions.items():
        host_tools[name], _ = fetch_tool(name, version, tools, host_os, host_arch)
        link = bin_dir / name
        link.unlink(missing_ok=True)
        link.symlink_to(host_tools[name].resolve())
        target, sha = fetch_tool(name, version, tools, "linux", profile.arch)
        shutil.copy2(target, build_dir / name)
        bundled_tools[name] = {"version": version, "artifact_sha256": sha}
    flux = host_tools["flux"]

    merged = RenderResult()
    olm_subscriptions: dict[str, dict[str, Any]] = {}
    olm_catalog_sources: dict[str, dict[str, Any]] = {}
    object_patches = [{**op, "kustomizations": []} for op in profile.object_patches]
    selected: list[str] = []
    base_ref: GitRef | None = None
    base_override: GitRef | None = None
    charts_cache = build_dir / "charts-cache"
    for index, variant in enumerate(profile.render_variants):
        if profile.gitops_base and base_override is None:
            # URL defaults to the base repo the CLI pins: read it from a plain init.
            url = profile.gitops_base.get("url") or render_cluster(
                cli, build_dir / "render-probe", profile, None, variant, bin_dir=bin_dir).base_repo_url
            base_override = resolve_git_ref(url, profile.gitops_base["ref"])
        rendered = render_cluster(cli, build_dir / f"render-{index}", profile, None, variant, base_override,
                                  bin_dir=bin_dir)
        selected = profile.select(rendered.catalog)
        if base_ref is None:
            base_ref = base_override or resolve_git_ref(rendered.base_repo_url, rendered.base_repo_release)
            base_repo = build_dir / f"gitops-base-{base_ref.commit[:12]}"
            checkout_git_ref(base_ref, base_repo)
        work = build_dir / f"work-{index}"
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(parents=True)
        charts_cache.mkdir(exist_ok=True)
        (work / "charts").symlink_to(charts_cache.resolve(), target_is_directory=True)
        renderer = ServiceRenderer(
            cluster_repo=rendered.cluster_repo, overlay_dir=rendered.overlay_dir, base_repo=base_repo,
            base_repo_url=rendered.base_repo_url, work_dir=work, sops_age_key=rendered.age_key,
            kube_version=profile.kube_version, helm_bin=str(host_tools["helm"]),
            kustomize_bin=str(host_tools["kustomize"]), sops_bin=str(host_tools["sops"]),
        )
        result = renderer.render()
        olm, olm_warnings = runtime_images.olm_subscription_images(
            renderer.objects_of_kind("Subscription"), renderer.objects_of_kind("CatalogSource"),
            pins=profile.olm_pins,
        )
        for image, origin in olm.items():
            result.add_image(image, origin)
        result.warnings.extend(olm_warnings)
        # Pinned Subscriptions and the Flux Kustomization that creates each:
        # the bastion patches them to Manual approval at the bundled CSV.
        for ks, sub in renderer.owned_objects("Subscription"):
            pkg = sub.get("spec", {}).get("name")
            if pkg in profile.olm_pins:
                key = f"{sub['metadata'].get('namespace', 'default')}/{sub['metadata']['name']}"
                entry = olm_subscriptions.setdefault(key, {
                    "package": pkg, "starting_csv": f"{pkg}.v{profile.olm_pins[pkg]}", "kustomizations": []})
                if ks not in entry["kustomizations"]:
                    entry["kustomizations"].append(ks)
        for index, op in enumerate(profile.object_patches):
            entry = object_patches[index]
            for ks, obj in renderer.owned_objects(op["kind"]):
                if obj["metadata"]["name"] == op["name"] and ks not in entry["kustomizations"]:
                    entry["kustomizations"].append(ks)
        # CatalogSources: the bastion points them at the bastion registry (OLM
        # recreates catalog pods whose image the Zarf agent rewrote, forever).
        for ks, cat in renderer.owned_objects("CatalogSource"):
            image = cat.get("spec", {}).get("image")
            if image:
                key = f"{cat['metadata'].get('namespace', 'default')}/{cat['metadata']['name']}"
                entry = olm_catalog_sources.setdefault(key, {"image": image, "kustomizations": []})
                if ks not in entry["kustomizations"]:
                    entry["kustomizations"].append(ks)
        label = ",".join(f"{s}={v.get('storage_type', '?')}" for s, v in sorted(variant.items())) or "default"
        _merge(merged, result, label)

    for image in runtime_images.flux_install_images(str(flux)):
        merged.add_image(image, f"flux/{profile.flux_version}")
    for image in profile.extra_images:
        merged.add_image(image, "profile/extra_images")

    pins: dict[str, str] = {}
    if profile.pin_floating:
        merged.images, pins = pin_floating_images(merged.images)

    missing: list[str] = []
    if profile.reference_images:
        reference = profile.reference_images.read_text().splitlines()
        missing, _ = compare_with_reference(merged.images, reference)
        allowed = {normalize_image(a) for a in profile.allow_missing}
        missing = [m for m in missing if m not in allowed]

    # Bundle artifacts beyond images: charts (pushed as OCI at deploy time),
    # the Zarf init package, and the bastion's own container images.
    chart_entries = collect_charts(merged.to_lock()["charts"], charts_cache, build_dir / "charts")
    init_package, init_sha = fetch_zarf_init(profile.zarf_version, profile.arch, build_dir)
    bastion_images = export_bastion_images(profile.bastion_images, host_tools["zarf"],
                                           build_dir / "bastion-images")

    assert base_ref is not None
    # Only official CLI releases rendered against a gitops-base tag are
    # release-grade; branch/commit builds are for testing upcoming versions.
    release_grade = cli_info["source"] == "release" and base_ref.kind == "tag"
    if cli_info["source"] != "release":
        merged.warnings.insert(0, (
            f"openCenter-cli {cli_info['kind']} {cli_info['ref']} built from source at "
            f"{cli_info['commit'][:12]}: bundle is not release-grade"))
    if base_ref.kind != "tag":
        merged.warnings.insert(0, (
            f"gitops-base {base_ref.kind} {base_ref.ref} at {base_ref.commit[:12]}: bundle is not release-grade"))

    airgap_base = vendor_gitops_base(base_repo, base_ref, build_dir, str(host_tools["kustomize"]))
    from opencenter_build.cluster_assets import collect_cluster_assets
    cluster_assets = collect_cluster_assets(
        base_repo, build_dir / "cluster-assets", host_tools["tofu"], host_tools["helm"],
        profile.calico_version, profile.ansible_hardening_ref, profile.arch)

    lock = {
        "schema_version": LOCK_SCHEMA_VERSION,
        "release_grade": release_grade,
        "opencenter_cli": cli_info,
        "tools": bundled_tools,
        "gitops_base": {**base_ref.as_lock(), "overridden": base_override is not None, **airgap_base},
        "services": sorted(selected),
        "olm_pins": profile.olm_pins,
        "olm_subscriptions": dict(sorted(olm_subscriptions.items())),
        "olm_catalog_sources": dict(sorted(olm_catalog_sources.items())),
        "object_patches": object_patches,
        "cluster_assets": cluster_assets,
        "render_variants": profile.render_variants,
        "floating_pins": pins,
        **merged.to_lock(),
        "charts": chart_entries,
        "zarf": {"version": profile.zarf_version, "init_package": init_package.name, "init_sha256": init_sha},
        "bastion_images": bastion_images,
        "reference_missing": missing,
    }
    (build_dir / "services.lock.json").write_text(json.dumps(lock, indent=2, default=str) + "\n")
    shutil.copy2(target_cli, build_dir / "opencenter")

    if merged.errors:
        raise ServiceBundleError("service rendering failed:\n  " + "\n  ".join(merged.errors))
    if missing:
        raise ServiceBundleError("images from the reference list are not bundled:\n  " + "\n  ".join(missing))
    return lock


def vendor_gitops_base(base_repo: Path, base_ref: GitRef, build_dir: Path, kustomize_bin: str) -> dict[str, Any]:
    """Vendor gitops-base's remote kustomize resources into ``<ref>-airgap``.

    Works on a copy of the checkout and writes ``gitops-base-airgap.bundle``
    (a git bundle of the airgap tag) into ``build_dir``. Returns the lock
    fields; empty if gitops-base has no remote resources.
    """
    from opencenter_build import gitops_vendor

    work = build_dir / "gitops-base-airgap"
    if work.exists():
        shutil.rmtree(work)
    subprocess.run(["git", "-c", "advice.detachedHead=false", "clone", "-q", str(base_repo), str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "-c", "advice.detachedHead=false", "checkout", "-q", base_ref.commit],
                   check=True)
    result = gitops_vendor.create_airgap_ref(
        work, base_ref.ref if base_ref.kind == "tag" else base_ref.commit[:12],
        lambda entry: gitops_vendor.fetch_remote(entry, kustomize_bin))
    if not result["tag"]:
        return {}
    bundle = build_dir / "gitops-base-airgap.bundle"
    # Incremental bundle: only the vendoring commit. Its parent (the pinned
    # gitops-base commit) is already in the Zarf mirror on the bastion.
    subprocess.run(["git", "-C", str(work), "bundle", "create", str(bundle.resolve()),
                    f"{base_ref.commit}..{result['tag']}"], check=True, capture_output=True)
    return {"airgap_tag": result["tag"], "airgap_commit": result["commit"],
            "airgap_bundle": bundle.name, "vendored": result["vendored"]}


def _merge(target: RenderResult, source: RenderResult, label: str) -> None:
    for image, origins in source.images.items():
        target.images.setdefault(image, set()).update(origins)
    target.charts.update(source.charts)
    target.kustomizations = sorted(set(target.kustomizations) | set(source.kustomizations))
    target.helmreleases = sorted(set(target.helmreleases) | set(source.helmreleases))
    target.git_sources.update(source.git_sources)
    target.helm_sources.update(source.helm_sources)
    for key, owners in source.helm_source_owners.items():
        target.helm_source_owners.setdefault(key, set()).update(owners)
    for key, owners in source.helmrelease_owners.items():
        target.helmrelease_owners.setdefault(key, set()).update(owners)
    target.errors.extend(f"[{label}] {e}" for e in source.errors)
    target.warnings.extend(w for w in source.warnings if w not in target.warnings)


BUNDLE_INDEX = "bundle.json"
BUNDLE_SUMS = "SHA256SUMS"


def write_bundle_index(dist: Path, lock: dict[str, Any], release: dict[str, str]) -> dict[str, Any]:
    """Write ``SHA256SUMS`` and ``bundle.json`` for every artifact in ``dist``.

    The bundle is the directory: transfer it as a whole, then run
    ``sha256sum -c SHA256SUMS`` on the bastion.
    """
    files = sorted(p for p in dist.iterdir() if p.is_file() and p.name not in (BUNDLE_SUMS, BUNDLE_INDEX)
                   and not p.name.endswith((".part", ".sha256")))
    entries = [{"file": p.name, "size_bytes": p.stat().st_size, "sha256": _sha256(p)} for p in files]
    (dist / BUNDLE_SUMS).write_text("".join(f"{e['sha256']}  {e['file']}\n" for e in entries))
    packages = {name: next((e["file"] for e in entries
                            if e["file"].startswith(f"zarf-package-opencenter-airgap-{name}-")), None)
                for name in ("bastion", "services")}
    index = {
        "schema_version": 1,
        "release": release,
        "release_grade": lock.get("release_grade", False),
        "opencenter_cli": lock.get("opencenter_cli"),
        "gitops_base": lock.get("gitops_base"),
        "services": lock.get("services", []),
        "zarf": {**(lock.get("zarf") or {}), "binary": "zarf"},
        "packages": packages,
        "files": entries,
        "install_order": [
            "sha256sum -c SHA256SUMS",
            "sudo install -m 0755 zarf /usr/local/bin/zarf",
            f"zarf package deploy {packages['bastion']} --confirm",
            "scripts/deploy/openstack/prepare_preprovisioned_ports.sh ... (OpenStack API side: VIP port, address pairs)",
            "/opt/opencenter/scripts/bastion/start-endpoints.sh --bastion-ip <ip> --cluster-domain <fqdn> --endpoint ...",
            "/opt/opencenter/scripts/deploy_cluster.sh --cluster <org>/<cluster> --bastion-ip <ip> --nodes nodes.yaml"
            " --site site.yaml",
            "/opt/opencenter/scripts/bastion/create-gitops-repo.sh <org>-<cluster>-gitops",
            "/opt/opencenter/scripts/deploy_services.sh --bundle <this directory> --cluster <org>/<cluster>"
            " --bastion-ip <ip> --site site.yaml",
        ],
    }
    (dist / BUNDLE_INDEX).write_text(json.dumps(index, indent=2) + "\n")
    return index


def write_image_list(lock: dict[str, Any], path: Path) -> int:
    """Write the bundle's service image list (one reference per line)."""
    images = sorted(lock["images"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(images) + "\n")
    return len(images)


def validate_site_services(lock: dict[str, Any], enabled: list[str]) -> list[str]:
    """Deploy-time check: services a site enables that the bundle lacks."""
    return sorted(set(enabled) - set(lock.get("services", [])))


__all__ = [
    "ServiceBundleError",
    "build_services_lock",
    "clone_gitops_base",
    "fetch_flux_cli",
    "fetch_opencenter_cli",
    "is_floating",
    "pin_floating_images",
    "prepare_render_config",
    "validate_site_services",
    "write_image_list",
]
