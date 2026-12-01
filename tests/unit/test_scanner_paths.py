"""Tests for deployable-file filtering in repository image discovery."""

from pathlib import Path

from opencenter_build.scanner import _is_scannable_file


def test_scans_deployable_yaml(tmp_path: Path) -> None:
    manifest = tmp_path / "roles" / "app" / "deployment.yaml"
    assert _is_scannable_file(manifest, tmp_path)


def test_ignores_documentation_and_examples(tmp_path: Path) -> None:
    assert not _is_scannable_file(tmp_path / "docs" / "registry.yaml", tmp_path)
    assert not _is_scannable_file(tmp_path / "examples" / "app.yaml", tmp_path)
    assert not _is_scannable_file(tmp_path / "README.md", tmp_path)


def test_ignores_tests_and_cached_sources(tmp_path: Path) -> None:
    assert not _is_scannable_file(tmp_path / "tests" / "fixture.yaml", tmp_path)
    assert not _is_scannable_file(tmp_path / "cache" / "copy" / "app.yml", tmp_path)
