"""Tests for offline service rendering (service_render / runtime_images)."""

from __future__ import annotations

import base64
import json
import shutil
import textwrap
from pathlib import Path

import pytest
import yaml

from opencenter_build import runtime_images
from opencenter_build.service_render import (
    ServiceRenderer,
    _mask_sops,
    compare_with_reference,
    deep_merge,
    iter_images,
    looks_like_image,
    normalize_image,
    set_target_path,
)

needs_kustomize = pytest.mark.skipif(shutil.which("kustomize") is None, reason="kustomize not installed")


# --------------------------------------------------------------------------- pure helpers


@pytest.mark.parametrize(
    "value",
    [
        "quay.io/jetstack/cert-manager-controller:v1.21.2",
        "registry.k8s.io/sig-storage/csi-provisioner:v5.1.0",
        "reg.kyverno.io/kyverno/kyverno:v1.19.1",
        "localhost:5000/team/app:1.0",
        "velero/velero:v1.18.1",
        "ghcr.io/x/y@sha256:" + "a" * 64,
    ],
)
def test_looks_like_image_accepts_references(value):
    assert looks_like_image(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "https://charts.jetstack.io",
        "{{ .Values.image }}",
        "quay.io/no-tag/repo",  # floating, no tag
        "some text with spaces:1",
        "observability/loki",  # namespace/name without tag
    ],
)
def test_looks_like_image_rejects_non_references(value):
    assert not looks_like_image(value)


def test_normalize_image_expands_docker_hub_shorthand():
    assert normalize_image("memcached:1.6.39-alpine") == "docker.io/library/memcached:1.6.39-alpine"
    assert normalize_image("velero/velero:v1.18.1") == "docker.io/velero/velero:v1.18.1"
    assert normalize_image("quay.io/a/b:1") == "quay.io/a/b:1"


def test_iter_images_covers_pod_specs_env_args_and_operator_keys():
    obj = {
        "kind": "Deployment",
        "spec": {"template": {"spec": {
            "initContainers": [{"name": "init", "image": "busybox:1.36"}],
            "containers": [{
                "name": "op",
                "image": "quay.io/prometheus-operator/prometheus-operator:v0.94.0",
                "args": ["--prometheus-config-reloader=quay.io/prometheus-operator/prometheus-config-reloader:v0.94.0",
                         "--log-level=info"],
                "env": [
                    {"name": "RELATED_IMAGE_KEYCLOAK", "value": "quay.io/keycloak/keycloak:26.8.2"},
                    {"name": "WATCH_NAMESPACE", "value": "keycloak"},
                ],
            }],
        }}},
        "data": {"docker_image": "ghcr.io/zalando/spilo-18:4.1-p2", "description": "not/an:image here"},
    }
    found = {img for img, _ in iter_images(obj, "t")}
    assert found == {
        "busybox:1.36",
        "quay.io/prometheus-operator/prometheus-operator:v0.94.0",
        "quay.io/prometheus-operator/prometheus-config-reloader:v0.94.0",
        "quay.io/keycloak/keycloak:26.8.2",
        "ghcr.io/zalando/spilo-18:4.1-p2",
    }


def test_deep_merge_merges_maps_and_replaces_lists():
    base = {"a": {"b": 1, "c": [1, 2]}, "d": 1}
    over = {"a": {"c": [3], "e": 2}}
    assert deep_merge(base, over) == {"a": {"b": 1, "c": [3], "e": 2}, "d": 1}
    assert base["a"]["c"] == [1, 2]  # input untouched


def test_set_target_path_builds_nested_dict():
    assert set_target_path("a.b.c", "x") == {"a": {"b": {"c": "x"}}}


def test_mask_sops_keeps_types_and_drops_metadata():
    text = textwrap.dedent("""\
        config:
          create: ENC[AES256_GCM,data:k/7=,iv:abc=,tag:def==,type:bool]
          secret: ENC[AES256_GCM,data:zz=,iv:abc=,tag:def==,type:str]
          plain: keep
        sops:
          age:
            - recipient: age1xyz
          version: 3.9.0
        """)
    data = yaml.safe_load(_mask_sops(text))
    assert data == {"config": {"create": False, "secret": "placeholder", "plain": "keep"}}


def test_compare_with_reference_ignores_digests_and_shorthand():
    missing, extra = compare_with_reference(
        ["docker.io/velero/velero:v1.18.1", "quay.io/a/b:1"],
        ["velero/velero:v1.18.1@sha256:" + "b" * 64, "quay.io/c/d:2"],
    )
    assert missing == ["quay.io/c/d:2"]
    assert extra == ["quay.io/a/b:1"]


# --------------------------------------------------------------------------- OLM resolution


def _fake_github(csv: dict) -> callable:
    def get(url: str) -> bytes:
        if url.startswith("https://api.github.com/"):
            assert "operators/keycloak-operator/26.8.2/manifests" in url
            return json.dumps([
                {"name": "keycloak-operator.clusterserviceversion.yaml", "download_url": "https://raw/csv"},
                {"name": "keycloak.crd.yaml", "download_url": "https://raw/crd"},
            ]).encode()
        assert url == "https://raw/csv"
        return yaml.safe_dump(csv).encode()

    return get


def test_olm_subscription_images_honours_profile_pin():
    csv = {"spec": {
        "relatedImages": [{"name": "keycloak", "image": "quay.io/keycloak/keycloak:26.8.2"}],
        "install": {"spec": {"deployments": [{"name": "op", "spec": {"template": {"spec": {
            "containers": [{"name": "op", "image": "quay.io/keycloak/keycloak-operator:26.8.2"}]}}}}]}},
    }}
    sub = {"metadata": {"name": "kc", "namespace": "keycloak"},
           "spec": {"name": "keycloak-operator", "source": "operatorhubio-catalog", "sourceNamespace": "olm",
                    "startingCSV": "keycloak-operator.v26.7.5", "installPlanApproval": "Automatic"}}
    cat = {"metadata": {"name": "operatorhubio-catalog", "namespace": "olm"},
           "spec": {"image": "quay.io/operatorhubio/catalog:latest"}}

    images, warnings = runtime_images.olm_subscription_images(
        [sub], [cat], get=_fake_github(csv), pins={"keycloak-operator": "26.8.2"}
    )
    assert set(images) == {
        "quay.io/operatorhubio/keycloak-operator:v26.8.2",
        "quay.io/keycloak/keycloak:26.8.2",
        "quay.io/keycloak/keycloak-operator:26.8.2",
    }
    assert warnings == []


def test_olm_subscription_without_pin_warns_on_automatic_approval():
    sub = {"metadata": {"name": "kc", "namespace": "keycloak"},
           "spec": {"name": "keycloak-operator", "source": "custom", "sourceNamespace": "olm",
                    "startingCSV": "keycloak-operator.v26.7.5", "installPlanApproval": "Automatic"}}
    images, warnings = runtime_images.olm_subscription_images([sub], [], get=lambda u: b"")
    assert images == {}
    assert any("Automatic" in w for w in warnings)
    assert any("not operatorhub.io" in w for w in warnings)


# --------------------------------------------------------------------------- Flux semantics (kustomize)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content))


@pytest.fixture
def repos(tmp_path: Path) -> dict[str, Path]:
    """A miniature cluster repo + gitops-base exercising Flux behaviours."""
    cluster, base = tmp_path / "cluster", tmp_path / "base"
    overlay = cluster / "applications/overlays/c1"
    _write(overlay / "services/fluxcd/kustomization.yaml", """\
        resources: [sources.yaml, app.yaml, olm.yaml, loose.yaml]
        """)
    _write(overlay / "services/fluxcd/sources.yaml", """\
        apiVersion: kustomize.toolkit.fluxcd.io/v1
        kind: Kustomization
        metadata: {name: sources, namespace: flux-system}
        spec:
          path: ./applications/overlays/c1/services/sources
          sourceRef: {kind: GitRepository, name: flux-system}
        """)
    _write(overlay / "services/fluxcd/app.yaml", """\
        apiVersion: kustomize.toolkit.fluxcd.io/v1
        kind: Kustomization
        metadata: {name: app-base, namespace: flux-system}
        spec:
          targetNamespace: app
          path: applications/base/services/app
          sourceRef: {kind: GitRepository, name: opencenter-app}
        """)
    _write(overlay / "services/fluxcd/olm.yaml", """\
        apiVersion: kustomize.toolkit.fluxcd.io/v1
        kind: Kustomization
        metadata: {name: olm, namespace: flux-system}
        spec:
          path: applications/overlays/c1/services/olm
          sourceRef: {kind: GitRepository, name: opencenter-olm-config}
        """)
    _write(overlay / "services/fluxcd/loose.yaml", """\
        apiVersion: kustomize.toolkit.fluxcd.io/v1
        kind: Kustomization
        metadata: {name: loose, namespace: flux-system}
        spec:
          path: ./applications/overlays/c1/services/loose
          sourceRef: {kind: GitRepository, name: flux-system}
        """)
    _write(overlay / "services/sources/kustomization.yaml", "resources: [repos.yaml]\n")
    _write(overlay / "services/sources/repos.yaml", """\
        apiVersion: source.toolkit.fluxcd.io/v1
        kind: GitRepository
        metadata: {name: opencenter-app, namespace: flux-system}
        spec: {url: https://github.com/opencenter-cloud/openCenter-gitops-base.git, ref: {tag: t1}}
        ---
        apiVersion: source.toolkit.fluxcd.io/v1
        kind: GitRepository
        metadata: {name: opencenter-olm, namespace: flux-system}
        spec: {url: https://github.com/opencenter-cloud/openCenter-gitops-base.git, ref: {tag: t1}}
        ---
        apiVersion: source.toolkit.fluxcd.io/v1
        kind: GitRepository
        metadata: {name: opencenter-olm-config, namespace: flux-system}
        spec:
          url: https://github.com/acme/cluster.git
          ref: {branch: main}
          include:
            - repository: {name: opencenter-olm}
              fromPath: applications/base/services/olm
              toPath: applications/overlays/c1/services/base/olm/
        """)
    # olm overlay consumes the included base (Flux GitRepository include).
    _write(overlay / "services/olm/kustomization.yaml", "resources: ['../base/olm/']\n")
    _write(base / "applications/base/services/olm/kustomization.yaml", "resources: [catalog.yaml]\n")
    _write(base / "applications/base/services/olm/catalog.yaml", """\
        apiVersion: operators.coreos.com/v1alpha1
        kind: CatalogSource
        metadata: {name: cat, namespace: olm}
        spec: {image: quay.io/operatorhubio/catalog:latest}
        """)
    # No kustomization.yaml: Flux generates one.
    _write(overlay / "services/loose/cron.yaml", """\
        apiVersion: batch/v1
        kind: CronJob
        metadata: {name: backup, namespace: kube-system}
        spec:
          schedule: "0 * * * *"
          jobTemplate: {spec: {template: {spec: {containers: [{name: b, image: docker.io/acme/backup:1.2.3}]}}}}
        """)
    # Base app: a Deployment whose namespace Flux overrides, plus a values Secret.
    values = base64.b64encode(b"image: {tag: x}\n---\nignored: true\n").decode()
    _write(base / "applications/base/services/app/kustomization.yaml", "resources: [deploy.yaml, values.yaml]\n")
    _write(base / "applications/base/services/app/deploy.yaml", """\
        apiVersion: apps/v1
        kind: Deployment
        metadata: {name: app, namespace: flux-system}
        spec:
          selector: {matchLabels: {a: b}}
          template:
            metadata: {labels: {a: b}}
            spec: {containers: [{name: app, image: "ghcr.io/acme/app:2.0.0"}]}
        """)
    _write(base / "applications/base/services/app/values.yaml", f"""\
        apiVersion: v1
        kind: Secret
        metadata: {{name: app-values, namespace: flux-system}}
        data: {{values.yaml: {values}}}
        """)
    return {"cluster": cluster, "overlay": overlay, "base": base, "work": tmp_path / "work"}


@needs_kustomize
def test_renderer_reproduces_flux_semantics(repos):
    renderer = ServiceRenderer(
        cluster_repo=repos["cluster"], overlay_dir=repos["overlay"], base_repo=repos["base"],
        base_repo_url="ssh://git@github.com/opencenter-cloud/openCenter-gitops-base", work_dir=repos["work"],
    )
    result = renderer.render()

    assert result.errors == []
    assert sorted(result.kustomizations) == ["app-base", "loose", "olm", "sources"]
    # include: the olm overlay resolved ../base/olm from gitops-base
    assert result.images["quay.io/operatorhubio/catalog:latest"] == {"ks/olm"}
    # generated kustomization for a directory without one
    assert "docker.io/acme/backup:1.2.3" in result.images
    # targetNamespace overrides the declared namespace
    deploy = renderer.objects_of_kind("Deployment")[0]
    assert deploy["metadata"]["namespace"] == "app"
    assert renderer.objects_of_kind("Secret")[0]["metadata"]["namespace"] == "app"
    assert "ghcr.io/acme/app:2.0.0" in result.images


@needs_kustomize
def test_values_from_uses_first_yaml_document_like_flux(repos):
    renderer = ServiceRenderer(
        cluster_repo=repos["cluster"], overlay_dir=repos["overlay"], base_repo=repos["base"],
        base_repo_url="https://github.com/opencenter-cloud/openCenter-gitops-base.git", work_dir=repos["work"],
    )
    renderer.render()
    hr = {"metadata": {"name": "app", "namespace": "app"},
          "spec": {"valuesFrom": [{"kind": "Secret", "name": "app-values"},
                                  {"kind": "Secret", "name": "missing", "optional": True}],
                   "values": {"image": {"repository": "r"}}}}
    assert renderer._merge_values(hr) == {"image": {"tag": "x", "repository": "r"}}
    assert any("2 YAML documents" in w for w in renderer.result.warnings)
