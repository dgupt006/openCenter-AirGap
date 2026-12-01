"""Vendor remote kustomize resources of gitops-base for the air gap.

Some gitops-base kustomizations list remote resources, e.g.
``github.com/kubernetes-csi/external-snapshotter//client/config/crd?ref=v8.2.1``
or ``https://github.com/operator-framework/.../crds.yaml``. Flux's
kustomize-controller fetches these at every reconcile, which cannot work on a
disconnected cluster, and the Zarf agent cannot rewrite them.

On the build VM this replaces each remote entry with a local file holding the
fetched content and records the change as one commit on top of the pinned
gitops-base ref, tagged ``<tag>-airgap``. The bundle mirrors that tag and the
bastion points the gitops-base GitRepositories at it, so the cluster builds
exactly the upstream manifests without network access.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import urllib.request
from pathlib import Path
from typing import Any, Callable

import yaml

VENDOR_DIR = "airgap-vendor"
KUSTOMIZATION_FILES = ("kustomization.yaml", "kustomization.yml", "Kustomization")


class VendorError(RuntimeError):
    pass


def is_remote(entry: str) -> bool:
    return bool(re.match(r"^(https?://|git@|ssh://|github\.com/|gitlab\.com/|bitbucket\.org/)", entry.strip()))


def vendor_name(entry: str) -> str:
    """Readable, collision-free file name for a remote resource."""
    stem = re.sub(r"[^a-zA-Z0-9]+", "-", re.sub(r"^[a-z]+://", "", entry)).strip("-")[:80].rstrip("-")
    return f"{stem}-{hashlib.sha256(entry.encode()).hexdigest()[:8]}.yaml"


def fetch_remote(entry: str, kustomize_bin: str = "kustomize",
                 download: Callable[[str], bytes] | None = None) -> str:
    """Content of one remote resource: a plain file URL or a remote kustomization."""
    if re.match(r"^https?://", entry) and re.search(r"\.ya?ml(\?.*)?$", entry):
        if download is None:
            with urllib.request.urlopen(entry, timeout=120) as resp:  # noqa: S310 - build VM only
                return resp.read().decode()
        return download(entry).decode()
    out = subprocess.run([kustomize_bin, "build", entry], capture_output=True, text=True, timeout=600)
    if out.returncode != 0:
        raise VendorError(f"kustomize build {entry}: {out.stderr.strip()[:400]}")
    return out.stdout


def vendor_tree(repo: Path, fetch: Callable[[str], str]) -> list[dict[str, Any]]:
    """Replace remote ``resources`` entries under ``repo`` with vendored files.

    Returns one record per replaced entry (kustomization, url, file, sha256).
    """
    records: list[dict[str, Any]] = []
    for kfile in sorted(p for name in KUSTOMIZATION_FILES for p in repo.rglob(name)):
        if ".git" in kfile.parts:
            continue
        text = kfile.read_text()
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError:
            continue
        if not isinstance(doc, dict) or not isinstance(doc.get("resources"), list):
            continue
        remote = [r for r in doc["resources"] if isinstance(r, str) and is_remote(r)]
        if not remote:
            continue
        vendor_dir = kfile.parent / VENDOR_DIR
        vendor_dir.mkdir(exist_ok=True)
        for entry in remote:
            content = fetch(entry)
            name = vendor_name(entry)
            (vendor_dir / name).write_text(f"# Vendored for the air gap from: {entry}\n{content}")
            local = f"{VENDOR_DIR}/{name}"
            # Edit the entry in place (keeps comments and ordering of the file).
            pattern = re.compile(r"""(^\s*-\s*)(["']?)""" + re.escape(entry) + r"""\2(\s*(#.*)?)$""", re.M)
            text, count = pattern.subn(lambda m: f'{m.group(1)}"{local}"{m.group(3)}', text)
            if count != 1:
                raise VendorError(f"{kfile}: cannot locate resource entry {entry}")
            records.append({
                "kustomization": str(kfile.relative_to(repo)), "url": entry, "file": str((kfile.parent / local).relative_to(repo)),
                "sha256": hashlib.sha256(content.encode()).hexdigest(),
            })
        kfile.write_text(text)
    return records


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if out.returncode != 0:
        raise VendorError(f"git {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout.strip()


def create_airgap_ref(repo: Path, tag: str, fetch: Callable[[str], str]) -> dict[str, Any]:
    """Commit vendored resources on top of the checked-out ref as tag ``<tag>-airgap``.

    Returns {"tag", "commit", "vendored": [...]}; tag is None if nothing is remote.
    """
    records = vendor_tree(repo, fetch)
    if not records:
        return {"tag": None, "commit": _git(repo, "rev-parse", "HEAD"), "vendored": []}
    airgap_tag = f"{tag}-airgap"
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=openCenter-airgap", "-c", "user.email=airgap@opencenter.local",
         "commit", "-q", "-m", f"airgap: vendor {len(records)} remote kustomize resource(s) of {tag}")
    _git(repo, "tag", "-f", airgap_tag)
    return {"tag": airgap_tag, "commit": _git(repo, "rev-parse", "HEAD"), "vendored": records}
