"""Unit tests for Zarf manifest generation.

This module contains unit tests that verify specific examples and edge cases
for Zarf manifest generation components.
"""

import tempfile
from pathlib import Path

import pytest
import yaml

from opencenter_build.config import BuildConfig
from opencenter_build.exceptions import ConfigError
from opencenter_build.zarf_generator import ZarfGenerator


@pytest.fixture
def sample_config():
    """Create sample BuildConfig for testing."""
    return BuildConfig(
        kubernetes_version="v1.34.3",
        kubespray_version="v2.24.0",
        kubespray_commit_sha="8a5d3d0c8e9f7b6a5c4d3e2f1a0b9c8d7e6f5a4b",
        ubuntu_version="24.04",
        container_runtime="containerd",
        cni_plugin="calico",
        terraform_version="1.6.6",
        fluxcd_version="v2.2.0",
        gitea_version="1.21.0",
        cert_manager_version="v1.13.0",
        ingress_nginx_version="v1.9.0",
        keycloak_version="21.1.1",
        prometheus_version="v2.48.0",
        grafana_version="10.2.0",
        opencenter_gitops_base_repo="https://github.com/opencenter-cloud/openCenter-gitops-base",
        opencenter_gitops_base_version="v1.0.0",
        opencenter_gitops_base_commit_sha="1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b",
        opencenter_container_registry="ghcr.io/opencenter-cloud",
        target_arch="amd64",
        python_version="3.12",
        repos=[],
        max_workers=4,
        output_dir=Path("dist"),
        raw_config={},
    )


@pytest.fixture
def generator(sample_config):
    """Create ZarfGenerator instance."""
    return ZarfGenerator(sample_config)


def test_generator_initialization(sample_config):
    """Test ZarfGenerator initialization."""
    generator = ZarfGenerator(sample_config)
    assert generator.config == sample_config


def test_images_component_includes_collected_images(sample_config, tmp_path, monkeypatch):
    """Collected image references are embedded in the generated package."""
    monkeypatch.chdir(tmp_path)
    image_list = tmp_path / "config" / "all-images.txt"
    image_list.parent.mkdir()
    image_list.write_text(
        "# discovered images\n"
        "registry.k8s.io/pause:3.10\n"
        "quay.io/example/app:v1\n"
        "/:\n"
        "https://github.com/example/repository\n"
        "quay.io/example/missing-tag:\n"
        "docker.io/myUserName/driverImage:v1\n"
        "docker.io/example/floating:latest\n"
        "docker.io/example/untagged\n"
        "kube-ovn:v1.16.6\n"
        "registry:2.8.3\n"
    )

    output_path = tmp_path / "zarf.yaml"
    ZarfGenerator(sample_config).generate(output_path)

    manifest = yaml.safe_load(output_path.read_text())
    images_component = next(
        component
        for component in manifest["components"]
        if component["name"] == "k8s-images"
    )
    assert images_component["images"] == [
        "quay.io/example/app:v1",
        "registry.k8s.io/pause:3.10",
        "registry:2.8.3",
    ]


def test_generate_creates_file(generator):
    """Test that generate() creates zarf.yaml file."""
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)

        assert output_path.exists()
        assert output_path.is_file()


def test_generate_valid_yaml(generator):
    """Test that generated file is valid YAML."""
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)

        content = output_path.read_text()
        manifest = yaml.safe_load(content)

        assert isinstance(manifest, dict)


def test_images_component_structure(generator):
    """Test images component structure.

    **Validates: Requirement 5.2**

    Verifies that the images component:
    - Has correct name and description
    - Is marked as optional (required=False)
        - Lets Zarf load images into its managed registry
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)

        manifest = yaml.safe_load(output_path.read_text())
        components = manifest["components"]

        images_component = next((c for c in components if c["name"] == "k8s-images"), None)

        assert images_component is not None
        assert images_component["name"] == "k8s-images"
        assert (
            images_component["description"] == "Container images for Kubernetes and core services"
        )
        assert images_component["required"] is False

        # Native Zarf image handling must not invoke the legacy tar loader.
        assert "actions" not in images_component


def test_charts_component_structure(generator):
    """Test charts component structure.

    **Validates: Requirement 5.3**

    Note: Current implementation includes charts in kubespray-core component
    as part of the files. This test verifies the kubespray-core component
    includes the necessary file paths for charts.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)

        manifest = yaml.safe_load(output_path.read_text())
        components = manifest["components"]

        kubespray_component = next((c for c in components if c["name"] == "kubespray-core"), None)

        assert kubespray_component is not None
        assert "files" in kubespray_component

        # Verify kubespray component includes necessary paths
        files = kubespray_component["files"]
        assert len(files) > 0


def test_repos_component_structure(generator):
    """Test repos component structure.

    **Validates: Requirement 5.4**

        The native kubespray-offline output tree includes its package repos.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)

        manifest = yaml.safe_load(output_path.read_text())
        components = manifest["components"]

        kubespray_component = next((c for c in components if c["name"] == "kubespray-core"), None)

        assert kubespray_component is not None
        assert "files" in kubespray_component

        # Verify the complete upstream output layout is included.
        files = kubespray_component["files"]
        assert files[0]["source"] == "build/kubespray-offline/outputs/"
        assert files[0]["target"].endswith("/offline/")


def test_files_component_structure(generator):
    """Test files component structure.

    **Validates: Requirement 5.5**

    Verifies that binary files and packages are included in components:
    - Bootstrap component has Python wheels
        - Kubespray component has the complete native offline payload
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)

        manifest = yaml.safe_load(output_path.read_text())
        components = manifest["components"]

        # Check bootstrap component for Python wheels
        bootstrap_component = next((c for c in components if c["name"] == "bootstrap-tools"), None)
        assert bootstrap_component is not None
        assert "files" in bootstrap_component

        bootstrap_files = bootstrap_component["files"]
        wheel_files = [f for f in bootstrap_files if "python-wheels" in f["source"]]
        assert len(wheel_files) > 0

        # Check kubespray component for the native offline payload
        kubespray_component = next((c for c in components if c["name"] == "kubespray-core"), None)
        assert kubespray_component is not None
        assert "files" in kubespray_component

        kubespray_files = kubespray_component["files"]
        assert kubespray_files[0]["source"] == "build/kubespray-offline/outputs/"


def test_actions_component_structure(generator):
    """Test actions component structure.

    **Validates: Requirement 5.5**

    Verifies that deployment actions are properly configured:
    - Bootstrap component has Python venv setup
    - Deploy component has bastion setup script
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)

        manifest = yaml.safe_load(output_path.read_text())
        components = manifest["components"]

        # Check bootstrap component actions
        bootstrap_component = next((c for c in components if c["name"] == "bootstrap-tools"), None)
        assert bootstrap_component is not None
        assert "actions" in bootstrap_component
        assert "onDeploy" in bootstrap_component["actions"]
        assert "after" in bootstrap_component["actions"]["onDeploy"]

        bootstrap_actions = bootstrap_component["actions"]["onDeploy"]["after"]
        assert len(bootstrap_actions) > 0

        # Verify Python venv creation action
        venv_action = next((a for a in bootstrap_actions if "venv" in a["cmd"]), None)
        assert venv_action is not None

        # Check deploy component actions
        deploy_component = next((c for c in components if c["name"] == "deploy-cluster"), None)
        assert deploy_component is not None
        assert "actions" in deploy_component
        assert "onDeploy" in deploy_component["actions"]
        assert "after" in deploy_component["actions"]["onDeploy"]

        deploy_actions = deploy_component["actions"]["onDeploy"]["after"]
        assert len(deploy_actions) > 0

        # Verify setup script action
        setup_action = next((a for a in deploy_actions if "setup-all.sh" in a["cmd"]), None)
        assert setup_action is not None


def test_metadata_version_stripping(sample_config):
    """Test that version 'v' prefix is stripped in metadata."""
    sample_config.opencenter_gitops_base_version = "v1.2.3"
    generator = ZarfGenerator(sample_config)

    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)

        manifest = yaml.safe_load(output_path.read_text())
        assert manifest["metadata"]["version"] == "1.2.3"


def test_metadata_architecture_from_config(sample_config):
    """Test that architecture is taken from config."""
    sample_config.target_arch = "arm64"
    generator = ZarfGenerator(sample_config)

    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)

        manifest = yaml.safe_load(output_path.read_text())
        assert manifest["metadata"]["architecture"] == "arm64"


def test_terraform_component_optional(generator):
    """Test that Terraform component is marked as optional."""
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)

        manifest = yaml.safe_load(output_path.read_text())
        components = manifest["components"]

        terraform_component = next(
            (c for c in components if c["name"] == "terraform-providers"), None
        )

        assert terraform_component is not None
        assert terraform_component["required"] is False


def test_directory_file_entries_are_not_templated(generator):
    """Binary/package directories must be copied byte-for-byte by Zarf."""
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)
        manifest = yaml.safe_load(output_path.read_text())

        for component in manifest["components"]:
            for entry in component.get("files", []):
                assert not entry.get("template", False), entry


def test_kubespray_payload_preserves_upstream_layout(generator):
    """Offline setup scripts and their relative assets stay together."""
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)
        manifest = yaml.safe_load(output_path.read_text())

        component = next(c for c in manifest["components"] if c["name"] == "kubespray-core")
        assert component["files"] == [
            {
                "source": "build/kubespray-offline/outputs/",
                "target": "/opt/opencenter/offline/",
                "executable": False,
                "template": False,
            }
        ]

        deploy = next(c for c in manifest["components"] if c["name"] == "deploy-cluster")
        action = deploy["actions"]["onDeploy"]["after"][0]
        assert action["dir"] == "/opt/opencenter/offline"
        assert "./setup-all.sh" in action["cmd"]


def test_no_unresolved_deploy_variables_in_paths_or_actions(generator):
    """Zarf does not template ###ZARF_VAR_*### in file targets or action cmd/dir.

    A literal placeholder there produced paths such as
    ``~/###ZARF_VAR_INSTALL_PATH###/python-wheels`` and broke
    ``python3 -m venv ###ZARF_VAR_INSTALL_PATH###/venv`` ('#' starts a comment).
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)
        manifest = yaml.safe_load(output_path.read_text())

        for component in manifest["components"]:
            for entry in component.get("files", []):
                assert "###" not in entry["target"], entry
                assert entry["target"].startswith("/"), entry
            for phase in component.get("actions", {}).values():
                for actions in phase.values():
                    for action in actions:
                        assert "###" not in action["cmd"], action
                        assert "###" not in action.get("dir", ""), action

        install_var = next(v for v in manifest["variables"] if v["name"] == "INSTALL_PATH")
        assert install_var["default"] == "/opt/opencenter"


def test_profile_build_pins_gitops_base_to_lock_commit(sample_config, tmp_path, monkeypatch):
    """A profile build packages gitops-base at the rendered commit, never a branch name."""
    import json

    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/components.yaml").write_text(yaml.safe_dump({"repositories": [
        {"name": "openCenter-gitops-base", "url": "https://github.com/opencenter-cloud/openCenter-gitops-base",
         "ref": "main"},
        {"name": "kubespray", "url": "https://github.com/kubernetes-sigs/kubespray.git", "ref": "v2.31.0"},
    ]}))
    lock = tmp_path / "services.lock.json"
    commit = "2a3a573c86f6f101fc19ac93e5b9a319d31a73a4"
    lock.write_text(json.dumps({"gitops_base": {
        "url": "https://github.com/opencenter-cloud/openCenter-gitops-base.git", "ref": "2026.03-rc05",
        "kind": "tag", "commit": commit}}))

    repos = ZarfGenerator(sample_config, services_lock=lock)._create_repos_component()["repos"]
    assert repos == [
        "https://github.com/kubernetes-sigs/kubespray.git@v2.31.0",
        f"https://github.com/opencenter-cloud/openCenter-gitops-base.git@{commit}",
    ]


def test_profile_packages_split_bastion_and_services(sample_config, tmp_path):
    """Bastion package (files only, no cluster) also carries charts; services package is images/repos."""
    import json

    services = tmp_path / "build" / "services"
    services.mkdir(parents=True)
    commit = "2a3a573c86f6f101fc19ac93e5b9a319d31a73a4"
    lock = services / "services.lock.json"
    lock.write_text(json.dumps({
        "images": ["quay.io/b/c:2", "quay.io/a/b:1", "docker.io/busybox:latest@sha256:" + "a" * 64],
        "floating_pins": {"docker.io/busybox:latest": "docker.io/busybox:latest@sha256:" + "a" * 64},
        "gitops_base": {"url": "https://github.com/opencenter-cloud/openCenter-gitops-base.git",
                        "ref": "2026.03-rc05", "kind": "tag", "commit": commit},
        "zarf": {"version": "1.0.1", "init_package": "zarf-init-amd64-v1.0.1.tar.zst"},
        "bastion_images": [{"name": "gitea", "file": "gitea.tar"}],
    }))

    paths = ZarfGenerator(sample_config, services_lock=lock).generate_profile_packages(
        tmp_path / "build" / "zarf", project_root=tmp_path)
    bastion = yaml.safe_load(paths["bastion"].read_text())
    services_pkg = yaml.safe_load(paths["services"].read_text())

    assert bastion["metadata"]["name"] == "opencenter-airgap-bastion"
    assert all("images" not in c and "repos" not in c for c in bastion["components"])
    names = [c["name"] for c in bastion["components"]]
    assert names == ["bootstrap-tools", "terraform-providers", "kubespray-core", "oc-tools",
                     "oc-bastion-images", "oc-cluster-files", "deploy-cluster"]
    for component in bastion["components"]:
        for entry in component.get("files", []):
            assert Path(entry["source"].rstrip("/")).is_absolute(), entry
    tools = {f["target"] for f in next(c for c in bastion["components"] if c["name"] == "oc-tools")["files"]}
    assert {"/opt/opencenter/bin/opencenter", "/opt/opencenter/bin/zarf",
            "/opt/opencenter/services/services.lock.json",
            "/opt/opencenter/zarf/zarf-init-amd64-v1.0.1.tar.zst"} <= tools
    deploy_cmds = [a["cmd"] for a in bastion["components"][-1]["actions"]["onDeploy"]["after"]]
    assert deploy_cmds == ["/opt/opencenter/scripts/bastion/setup-bastion.sh",
                           "/opt/opencenter/scripts/bastion/start-gitea.sh"]

    assert services_pkg["metadata"]["name"] == "opencenter-airgap-services"
    comps = {c["name"]: c for c in services_pkg["components"]}
    assert comps["oc-images"]["images"] == [
        "docker.io/busybox:latest", "docker.io/busybox:latest@sha256:" + "a" * 64,
        "quay.io/a/b:1", "quay.io/b/c:2"]
    assert comps["oc-gitops-base"]["repos"] == [
        "https://github.com/opencenter-cloud/openCenter-gitops-base.git@2026.03-rc05"]
    assert "oc-charts" not in comps
    cluster_files = next(c for c in bastion["components"] if c["name"] == "oc-cluster-files")["files"]
    assert {f["target"] for f in cluster_files} >= {"/opt/opencenter/services/charts/",
                                                  "/opt/opencenter/cluster-assets/"}


def test_custom_install_path_is_applied_everywhere(sample_config):
    generator = ZarfGenerator(sample_config, install_path="/srv/oc")
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)
        text = output_path.read_text()
        assert "/opt/opencenter" not in text
        assert "/srv/oc/offline/" in text
        assert "/srv/oc/venv" in text


def test_deploy_scripts_are_packaged(generator):
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)
        manifest = yaml.safe_load(output_path.read_text())
        bootstrap = next(c for c in manifest["components"] if c["name"] == "bootstrap-tools")
        assert {
            "source": "scripts/deploy/",
            "target": "/opt/opencenter/scripts/",
            "executable": True,
        } in bootstrap["files"]


def test_required_components_marked_required(generator):
    """Test that required components are marked as required."""
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)

        manifest = yaml.safe_load(output_path.read_text())
        components = manifest["components"]

        required_component_names = ["bootstrap-tools", "kubespray-core", "deploy-cluster"]

        for name in required_component_names:
            component = next((c for c in components if c["name"] == name), None)
            assert component is not None, f"Component {name} should exist"
            assert component["required"] is True, f"Component {name} should be required"


def test_variables_have_defaults(generator):
    """Test that all variables have default values."""
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "zarf.yaml"
        generator.generate(output_path)

        manifest = yaml.safe_load(output_path.read_text())
        variables = manifest["variables"]

        for var in variables:
            assert "default" in var, f"Variable {var['name']} should have default"


def test_generate_creates_parent_directories(generator):
    """Test that generate() creates parent directories if needed."""
    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "subdir" / "nested" / "zarf.yaml"
        generator.generate(output_path)

        assert output_path.exists()
        assert output_path.parent.exists()


def test_terraformrc_command_format(generator):
    """Test that .terraformrc command is properly formatted."""
    cmd = generator._create_terraformrc_command()

    assert "cat > /root/.terraformrc" in cmd
    assert "EOF" in cmd
    assert "plugin_cache_dir" in cmd
    assert "filesystem_mirror" in cmd
    assert 'path    = "/opt/opencenter/terraform-mirror"' in cmd
    assert "###" not in cmd


def test_image_load_command_format(generator):
    """Test that image load command is properly formatted."""
    cmd = generator._create_image_load_command()

    assert "/opt/opencenter/images" in cmd
    assert "###" not in cmd
    assert "podman" in cmd
    assert "registry:2.8.3" in cmd
    assert "load-push-all-images.sh" in cmd
