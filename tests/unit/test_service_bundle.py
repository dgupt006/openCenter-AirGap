"""Tests for the build profile and services-bundle resolution (no network)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from opencenter_build import service_bundle
from opencenter_build.exceptions import ConfigError
from opencenter_build.profile import DEFAULT_PROFILE_PATH, BuildProfile
from opencenter_build.service_bundle import (
    ServiceBundleError,
    is_floating,
    pin_floating_images,
    prepare_render_config,
    validate_site_services,
)

CATALOG = ["cert-manager", "harbor", "keycloak", "loki", "velero", "vsphere-csi"]


def _profile(tmp_path: Path, **values) -> Path:
    path = tmp_path / "profile.yaml"
    path.write_text(yaml.safe_dump({"opencenter_cli": "1.0.0-rc08", **values}))
    return path


# --------------------------------------------------------------------------- profile


def test_repository_default_profile_loads():
    repo_root = Path(__file__).resolve().parents[2]
    profile = BuildProfile.load(repo_root / DEFAULT_PROFILE_PATH)
    assert profile.opencenter_cli == "1.0.0-rc08"
    assert profile.services == "all"
    assert profile.olm_pins == {"keycloak-operator": "26.8.2"}
    assert profile.reference_images is not None and profile.reference_images.exists()


def test_profile_all_selects_full_catalog_minus_excludes(tmp_path):
    profile = BuildProfile.load(_profile(tmp_path, services="all", exclude=["vsphere-csi"]))
    assert profile.select(CATALOG) == ["cert-manager", "harbor", "keycloak", "loki", "velero"]


def test_profile_explicit_list_rejects_unknown_services(tmp_path):
    profile = BuildProfile.load(_profile(tmp_path, services=["harbor", "nope"]))
    with pytest.raises(ConfigError, match="nope"):
        profile.select(CATALOG)


def test_profile_rejects_unknown_keys_and_missing_cli(tmp_path):
    with pytest.raises(ConfigError, match="unknown keys"):
        BuildProfile.load(_profile(tmp_path, servcies="all"))
    bad = tmp_path / "bad.yaml"
    bad.write_text("services: all\n")
    with pytest.raises(ConfigError, match="opencenter_cli"):
        BuildProfile.load(bad)


def test_profile_normalises_versions_and_reference_path(tmp_path):
    (tmp_path / "ref.txt").write_text("quay.io/a/b:1\n")
    profile = BuildProfile.load(
        _profile(tmp_path, olm_pins={"keycloak-operator": "v26.8.2"}, flux_version="v2.9.3",
                 reference_images="ref.txt")
    )
    assert profile.olm_pins == {"keycloak-operator": "26.8.2"}
    assert profile.flux_version == "2.9.3"
    assert profile.reference_images == (tmp_path / "ref.txt").resolve()


# --------------------------------------------------------------------------- render config


def test_prepare_render_config_enables_selection_and_fills_placeholders():
    config = {
        "opencenter": {"services": {
            "harbor": {"enabled": False, "namespace": "harbor"},
            "loki": {"enabled": True, "namespace": "observability"},
            "kafka-cluster": {"enabled": True},
        }},
        "secrets": {"loki": {"s3_secret_access_key": "CHANGEME"}, "nested": [{"x": "CHANGEME"}]},
    }
    out = prepare_render_config(config, ["harbor", "loki"], {"loki": {"bucket_name": "custom"}})
    svc = out["opencenter"]["services"]
    assert svc["harbor"]["enabled"] and svc["harbor"]["s3_endpoint"].endswith(".invalid")
    assert svc["loki"]["bucket_name"] == "custom"
    assert svc["kafka-cluster"]["enabled"] is False
    assert "CHANGEME" not in yaml.safe_dump(out)
    assert config["secrets"]["loki"]["s3_secret_access_key"] == "CHANGEME"  # input untouched


# --------------------------------------------------------------------------- digests


@pytest.mark.parametrize(
    ("image", "floating"),
    [
        ("docker.io/busybox:latest", True),
        ("quay.io/operator-framework/opm", True),
        ("docker.io/csengteam/etcd-backup@sha256:" + "c" * 64, False),
        ("quay.io/jetstack/cert-manager-controller:v1.21.2", False),
        ("localhost:5000/a/b", True),
    ],
)
def test_is_floating(image, floating):
    assert is_floating(image) is floating


def test_pin_floating_images_uses_digest_tool(monkeypatch):
    monkeypatch.setattr(service_bundle, "_digest_tool", lambda: ["crane", "digest"])
    calls = []

    def fake_run(cmd, cwd=None):
        calls.append(cmd)
        return "sha256:" + "d" * 64 + "\n"

    monkeypatch.setattr(service_bundle, "_run", fake_run)
    images = {"docker.io/busybox:latest": {"hr/x"}, "quay.io/a/b:1": {"hr/y"}}
    pinned, pins = pin_floating_images(images)
    assert pins == {"docker.io/busybox:latest": "docker.io/busybox:latest@sha256:" + "d" * 64}
    assert set(pinned) == {"quay.io/a/b:1", "docker.io/busybox:latest@sha256:" + "d" * 64}
    assert calls == [["crane", "digest", "docker.io/busybox:latest"]]


def test_pin_floating_images_requires_a_tool(monkeypatch):
    monkeypatch.setattr(service_bundle, "_digest_tool", lambda: None)
    with pytest.raises(ServiceBundleError, match="busybox:latest"):
        pin_floating_images({"docker.io/busybox:latest": set()})


# --------------------------------------------------------------------------- checksums / git


def test_verify_checksum(tmp_path):
    binary = tmp_path / "opencenter-1.0.0-rc08-linux-amd64"
    binary.write_bytes(b"binary")
    good = hashlib.sha256(b"binary").hexdigest()
    sums = tmp_path / "checksums.txt"
    sums.write_text(f"{good}  {binary.name}\n{'0' * 64}  other\n")
    assert service_bundle._verify(binary, sums) == good
    sums.write_text(f"{'1' * 64}  {binary.name}\n")
    with pytest.raises(ServiceBundleError, match="checksum mismatch"):
        service_bundle._verify(binary, sums)
    sums.write_text(f"{good}  something-else\n")
    with pytest.raises(ServiceBundleError, match="not listed"):
        service_bundle._verify(binary, sums)


PEELED = "2a3a573c86f6f101fc19ac93e5b9a319d31a73a4"
BRANCH_HEAD = "e92211d2" + "0" * 32


def _fake_git(monkeypatch, head: str):
    calls: list[list[str]] = []

    def fake_run(cmd, cwd=None):
        calls.append(cmd)
        if cmd[1] == "ls-remote":
            wanted = cmd[3:]
            lines = {
                "refs/tags/2026.03-rc05": "84f5fcaec3afe4cba5db3a17609e6c0ba1c0fb6b",
                "refs/tags/2026.03-rc05^{}": PEELED,
                "refs/heads/main": BRANCH_HEAD,
            }
            return "".join(f"{lines[r]}\t{r}\n" for r in wanted if r in lines)
        if "rev-parse" in cmd:
            return head + "\n"
        return ""

    monkeypatch.setattr(service_bundle, "_run", fake_run)
    return calls


def test_resolve_git_ref_kinds(monkeypatch):
    _fake_git(monkeypatch, PEELED)
    tag = service_bundle.resolve_git_ref("https://x/repo.git", "2026.03-rc05")
    assert (tag.kind, tag.commit) == ("tag", PEELED)  # peeled commit, not the tag object
    branch = service_bundle.resolve_git_ref("https://x/repo.git", "main")
    assert (branch.kind, branch.commit) == ("branch", BRANCH_HEAD)
    commit = service_bundle.resolve_git_ref("https://x/repo.git", "a" * 40)
    assert (commit.kind, commit.commit) == ("commit", "a" * 40)
    with pytest.raises(ServiceBundleError, match="not a tag, branch or full commit"):
        service_bundle.resolve_git_ref("https://x/repo.git", "feature-x")


def test_clone_gitops_base_verifies_commit(monkeypatch, tmp_path):
    _fake_git(monkeypatch, PEELED)
    gref = service_bundle.clone_gitops_base("https://x/repo.git", "2026.03-rc05", tmp_path / "b")
    assert gref.commit == PEELED
    _fake_git(monkeypatch, "f" * 40)
    with pytest.raises(ServiceBundleError, match="ref points to"):
        service_bundle.clone_gitops_base("https://x/repo.git", "2026.03-rc05", tmp_path / "b")
    with pytest.raises(ServiceBundleError, match="does not pin"):
        service_bundle.clone_gitops_base("https://x/repo.git", "", tmp_path / "b")


def test_checkout_branch_reports_moved_branch(monkeypatch, tmp_path):
    _fake_git(monkeypatch, "b" * 40)
    gref = service_bundle.GitRef("https://x/repo.git", "main", "branch", BRANCH_HEAD)
    with pytest.raises(ServiceBundleError, match="branch moved"):
        service_bundle.checkout_git_ref(gref, tmp_path / "c")


def test_checkout_commit_fetches_by_sha(monkeypatch, tmp_path):
    sha = "c" * 40
    calls = _fake_git(monkeypatch, sha)
    service_bundle.checkout_git_ref(service_bundle.GitRef("https://x/repo.git", sha, "commit", sha), tmp_path / "c")
    assert ["git", "-C", str(tmp_path / "c"), "fetch", "--quiet", "--depth", "1", "https://x/repo.git", sha] in calls


def test_build_cli_from_source_uses_release_recipe(monkeypatch, tmp_path):
    _fake_git(monkeypatch, BRANCH_HEAD)
    monkeypatch.setattr(service_bundle.shutil, "which", lambda name: "/usr/bin/go" if name == "go" else None)
    builds: list[tuple[list[str], dict]] = []

    def fake_subprocess_run(cmd, cwd=None, env=None, **kwargs):
        builds.append((cmd, env))
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"bin")
        return subprocess_result()

    class subprocess_result:  # noqa: N801 - minimal CompletedProcess stand-in
        returncode = 0
        stderr = ""

    monkeypatch.setattr(service_bundle.subprocess, "run", fake_subprocess_run)
    gref = service_bundle.GitRef("https://x/cli.git", "main", "branch", BRANCH_HEAD)
    out = service_bundle.build_opencenter_cli(gref, tmp_path / "src", tmp_path, [("linux", "amd64")])
    assert out[("linux", "amd64")].name == f"opencenter-main-{BRANCH_HEAD[:12]}-linux-amd64"
    cmd, env = builds[0]
    assert cmd[:3] == ["/usr/bin/go", "build", "-trimpath"]
    ldflags = cmd[cmd.index("-ldflags") + 1]
    assert f"-X main.gitCommit={BRANCH_HEAD}" in ldflags and "-X main.gitBranch=main" in ldflags
    assert (env["GOOS"], env["GOARCH"]) == ("linux", "amd64")


def test_build_cli_from_source_requires_go(monkeypatch, tmp_path):
    monkeypatch.setattr(service_bundle.shutil, "which", lambda name: None)
    gref = service_bundle.GitRef("https://x/cli.git", "main", "branch", BRANCH_HEAD)
    with pytest.raises(ServiceBundleError, match="needs Go"):
        service_bundle.build_opencenter_cli(gref, tmp_path / "src", tmp_path, [("linux", "amd64")])


def test_profile_gitops_base_override_validation(tmp_path):
    profile = BuildProfile.load(_profile(tmp_path, opencenter_cli="main", gitops_base={"ref": "main"}))
    assert profile.opencenter_cli == "main" and profile.gitops_base == {"ref": "main"}
    with pytest.raises(ConfigError, match="only 'url' and 'ref'"):
        BuildProfile.load(_profile(tmp_path, gitops_base={"branch": "main"}))
    with pytest.raises(ConfigError, match="gitops_base.ref"):
        BuildProfile.load(_profile(tmp_path, gitops_base={"url": "https://x"}))


def test_fetch_tool_verifies_and_extracts(monkeypatch, tmp_path):
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"#!/bin/sh\necho helm\n"
        info = tarfile.TarInfo("linux-amd64/helm")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    archive = buf.getvalue()
    sha = hashlib.sha256(archive).hexdigest()

    def fake_download(url, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        if url.endswith(".sha256sum"):
            dest.write_text(f"{sha}  helm-v3.22.1-linux-amd64.tar.gz\n")
        else:
            assert url == "https://get.helm.sh/helm-v3.22.1-linux-amd64.tar.gz"
            dest.write_bytes(archive)
        return dest

    monkeypatch.setattr(service_bundle, "_download", fake_download)
    binary, digest = service_bundle.fetch_tool("helm", "3.22.1", tmp_path, "linux", "amd64")
    assert digest == sha
    assert binary.read_bytes().endswith(b"echo helm\n")
    assert binary.stat().st_mode & 0o111


def test_fetch_tool_rejects_tampered_artifact(monkeypatch, tmp_path):
    def fake_download(url, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        if "checksums" in url:
            dest.write_text(f"{'0' * 64}  sops-v3.13.3.linux.amd64\n")
        else:
            dest.write_bytes(b"tampered")
        return dest

    monkeypatch.setattr(service_bundle, "_download", fake_download)
    with pytest.raises(ServiceBundleError, match="checksum mismatch"):
        service_bundle.fetch_tool("sops", "3.13.3", tmp_path, "linux", "amd64")


def test_download_retries_then_fails_cleanly(monkeypatch, tmp_path):
    import urllib.error

    attempts = []

    def flaky(url, timeout):
        attempts.append(url)
        raise urllib.error.URLError("timed out")

    monkeypatch.setattr(service_bundle.urllib.request, "urlopen", flaky)
    with pytest.raises(ServiceBundleError, match="after 3 attempts"):
        service_bundle._download("https://example.invalid/x", tmp_path / "x")
    assert len(attempts) == 3
    assert not (tmp_path / "x").exists() and not (tmp_path / "x.part").exists()


def test_tools_env_puts_pinned_tools_first(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin")
    env = service_bundle.tools_env(tmp_path)
    assert env["PATH"].split(":")[:2] == [str(tmp_path.resolve()), "/usr/bin"]
    assert service_bundle.tools_env(None) is None


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("https://charts.jetstack.io", "charts-jetstack-io"),
        ("oci://docker.io/envoyproxy", "docker-io-envoyproxy"),
        ("https://kubernetes.github.io/cloud-provider-openstack/", "kubernetes-github-io-cloud-provider-openstack"),
        ("https://opensource.zalando.com/postgres-operator/charts/postgres-operator",
         "opensource-zalando-com-postgres-operator-charts-postgres-operator"),
    ],
)
def test_chart_repo_key(url, key):
    assert service_bundle.chart_repo_key(url) == key


def test_collect_charts_copies_and_records_oci_path(tmp_path):
    cache = tmp_path / "cache" / "https_charts.jetstack.io_cert-manager_v1.21.2"
    cache.mkdir(parents=True)
    (cache / "cert-manager-v1.21.2.tgz").write_bytes(b"chart")
    entries = service_bundle.collect_charts(
        [{"name": "cert-manager", "version": "v1.21.2", "repo": "https://charts.jetstack.io"}],
        tmp_path / "cache", tmp_path / "charts")
    assert entries[0]["file"] == "charts-jetstack-io/cert-manager-v1.21.2.tgz"
    assert entries[0]["oci_repository"] == "charts/charts-jetstack-io"
    assert (tmp_path / "charts" / entries[0]["file"]).read_bytes() == b"chart"
    with pytest.raises(ServiceBundleError, match="not found"):
        service_bundle.collect_charts([{"name": "x", "version": "1", "repo": "https://r"}],
                                      tmp_path / "cache", tmp_path / "charts")


def test_write_bundle_index_checksums_every_artifact(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    for name in ("zarf", "zarf-init-amd64-v1.0.1.tar.zst", "zarf-package-opencenter-airgap-bastion-amd64-1.0.0.tar.zst",
                 "zarf-package-opencenter-airgap-services-amd64-1.0.0.tar.zst", "artifact-manifest.json"):
        (dist / name).write_bytes(name.encode())
    (dist / "package.sha256").write_text("stale\n")
    index = service_bundle.write_bundle_index(
        dist, {"release_grade": True, "services": ["harbor"], "zarf": {"version": "1.0.1"}},
        {"opencenter_airgap_version": "1.0.0", "source_revision": "abc"})
    sums = (dist / "SHA256SUMS").read_text().splitlines()
    assert len(sums) == 5 and not any("package.sha256" in s for s in sums)
    expected = hashlib.sha256(b"zarf").hexdigest()
    assert f"{expected}  zarf" in sums
    assert index["packages"] == {
        "bastion": "zarf-package-opencenter-airgap-bastion-amd64-1.0.0.tar.zst",
        "services": "zarf-package-opencenter-airgap-services-amd64-1.0.0.tar.zst",
    }
    assert json.loads((dist / "bundle.json").read_text())["release_grade"] is True


def test_zarf_tool_url_uses_capitalised_os(monkeypatch, tmp_path):
    urls = []

    def fake_download(url, dest):
        urls.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if url.endswith("checksums.txt"):
            dest.write_text(f"{hashlib.sha256(b'zarf').hexdigest()}  zarf_v1.0.1_Linux_amd64\n")
        else:
            dest.write_bytes(b"zarf")
        return dest

    monkeypatch.setattr(service_bundle, "_download", fake_download)
    service_bundle.fetch_tool("zarf", "1.0.1", tmp_path, "linux", "amd64")
    assert "https://github.com/zarf-dev/zarf/releases/download/v1.0.1/zarf_v1.0.1_Linux_amd64" in urls


def test_validate_site_services_reports_unbundled():
    lock = {"services": ["harbor", "loki"]}
    assert validate_site_services(lock, ["loki", "longhorn", "harbor"]) == ["longhorn"]
