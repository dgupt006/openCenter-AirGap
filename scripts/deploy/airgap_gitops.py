#!/usr/bin/env python3
"""Adapt an openCenter-cli cluster overlay to the air-gapped bastion.

openCenter-cli renders the cluster GitOps overlay for a connected site. This
adds the air-gap changes as Flux Kustomization ``spec.patches`` (and edits to
the overlay's own source files), so the CLI output stays reviewable and the
change set is re-applied identically after every ``cluster generate``:

* Helm sources: every HelmRepository (HTTP or OCI) becomes an OCI
  HelmRepository on the bastion registry (``oci://<registry>/charts/<key>``,
  where the build pushed the bundled chart), ``insecure`` (plain-HTTP
  registry), and labelled ``zarf.dev/agent: ignore``. The Zarf agent skips
  non-OCI HelmRepositories, and for OCI ones it would add a ``private-registry``
  secretRef that does not exist in namespaces Flux creates later; the bastion
  registry allows anonymous pulls.
* Cluster repository: GitRepositories that point at the cluster repo get the
  configured URL (rc08 renders the https variant on the SSH port when the
  base-source auth method is ``token``) and ``zarf.dev/agent: ignore``: the
  agent keeps URLs already on the git server but replaces their secretRef with
  its HTTP credential, which breaks SSH deploy-key auth.
  gitops-base GitRepositories keep their URL (the Zarf agent maps it to the
  mirrored repository) but move to the bundle's ``<tag>-airgap`` ref, where
  remote kustomize resources are vendored (opencenter_build.gitops_vendor).
* OLM: Subscriptions pinned in the bundle profile get Manual approval and the
  bundled ``startingCSV`` (otherwise OLM upgrades past the bundled images).

The bundle lock (``services.lock.json``) supplies the Helm sources, their
owning Flux Kustomizations, the chart locations and the Subscription pins.

Usage:
  airgap_gitops.py --overlay <repo>/applications/overlays/<cluster> \
      --lock /opt/opencenter/services/services.lock.json \
      --registry 10.253.0.10:35000 --repo-url ssh://git@10.253.0.10:2222/org/repo.git [--check]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

FLUX_KS_API = "kustomize.toolkit.fluxcd.io/"
ZARF_IGNORE = {"zarf.dev/agent": "ignore"}
MARKER = "airgap_gitops.py"  # recorded in patches this tool owns


class AirgapError(RuntimeError):
    pass


# ---- YAML helpers ----------------------------------------------------------


class _Dumper(yaml.SafeDumper):
    # Indent block sequences under their key, as openCenter-cli writes them,
    # so the diff against the CLI output shows only the air-gap changes.
    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        return super().increase_indent(flow, False)


def _str_presenter(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_Dumper.add_representer(str, _str_presenter)


def load_docs(path: Path) -> list[Any]:
    return [d for d in yaml.safe_load_all(path.read_text()) if d is not None]


def dump_docs(docs: list[Any]) -> str:
    return "".join("---\n" + yaml.dump(d, Dumper=_Dumper, sort_keys=False, width=1000) for d in docs)


# ---- lock-derived inputs ---------------------------------------------------


def chart_repo_key(url: str) -> str:
    """Same as opencenter_build.service_bundle.chart_repo_key (build side)."""
    stripped = re.sub(r"^[a-z]+://", "", url.strip().lower()).rstrip("/")
    return re.sub(r"[^a-z0-9]+", "-", stripped).strip("-")


def helm_targets(lock: dict[str, Any], registry: str) -> dict[str, dict[str, Any]]:
    """HelmRepository name -> {url, owners}. Owners None means unknown."""
    owners = lock.get("helm_source_owners")
    oci_by_repo = {c["repo"].rstrip("/"): c["oci_repository"] for c in lock.get("charts", [])}
    targets: dict[str, dict[str, Any]] = {}
    for key, url in (lock.get("helm_sources") or {}).items():
        name = key.split("/", 1)[1]
        repo = oci_by_repo.get(url.rstrip("/"), f"charts/{chart_repo_key(url)}")
        new_url = f"oci://{registry}/{repo}"
        if name in targets and targets[name]["url"] != new_url:
            # Flux patches select by name (namespaces are set after patching
            # via targetNamespace), so one name must map to one source.
            raise AirgapError(f"HelmRepository name {name} is used for different sources")
        entry = targets.setdefault(name, {"url": new_url, "owners": set() if owners is not None else None})
        if owners is not None:
            entry["owners"].update(owners.get(key, []))
    return targets


def _same_repo(a: str, b: str) -> bool:
    """True if two Git URLs name the same host:port/path (scheme/user ignored)."""
    def norm(u: str) -> tuple[str, str]:
        p = urlsplit(u)
        return (f"{p.hostname}:{p.port}", p.path.rstrip("/").removesuffix(".git"))
    return norm(a) == norm(b)


# ---- patches ---------------------------------------------------------------


def helmrepo_patch(name: str, url: str) -> dict[str, Any]:
    body = {
        "apiVersion": "source.toolkit.fluxcd.io/v1",
        "kind": "HelmRepository",
        "metadata": {"name": name, "labels": dict(ZARF_IGNORE), "annotations": {"opencenter/airgap": MARKER}},
        "spec": {"type": "oci", "url": url, "insecure": True},
    }
    return {"patch": yaml.dump(body, Dumper=_Dumper, sort_keys=False),
            "target": {"group": "source.toolkit.fluxcd.io", "kind": "HelmRepository", "name": name}}


def subscription_patch(name: str, starting_csv: str) -> dict[str, Any]:
    body = {
        "apiVersion": "operators.coreos.com/v1alpha1",
        "kind": "Subscription",
        "metadata": {"name": name, "annotations": {"opencenter/airgap": MARKER}},
        "spec": {"installPlanApproval": "Manual", "startingCSV": starting_csv},
    }
    return {"patch": yaml.dump(body, Dumper=_Dumper, sort_keys=False),
            "target": {"group": "operators.coreos.com", "kind": "Subscription", "name": name}}


def registry_image(image: str, registry: str, pins: dict[str, str]) -> str:
    """The reference the Zarf agent would produce, preferring the build-time digest.

    OLM recreates a catalog pod whose image differs from its CatalogSource,
    and the agent rewrites every pod image, so the CatalogSource must already
    name the registry copy (the agent leaves registry-host images alone).
    """
    image = pins.get(image, image)
    ref, _, digest = image.partition("@")
    first = ref.split("/", 1)[0]
    has_host = "/" in ref and ("." in first or ":" in first or first == "localhost")
    name = ref if has_host else f"docker.io/{ref if '/' in ref else 'library/' + ref}"
    last = name.rsplit("/", 1)[-1]
    tag = None
    if ":" in last:
        name, tag = name.rsplit(":", 1)
    path = name.split("/", 1)[1]
    if digest:
        return f"{registry}/{path}@{digest}"
    tag = tag or "latest"
    return f"{registry}/{path}:{tag}-zarf-{zlib.crc32(name.encode())}"


def catalog_source_patch(name: str, image: str) -> dict[str, Any]:
    body = {
        "apiVersion": "operators.coreos.com/v1alpha1",
        "kind": "CatalogSource",
        "metadata": {"name": name, "annotations": {"opencenter/airgap": MARKER}},
        "spec": {"image": image},
    }
    return {"patch": yaml.dump(body, Dumper=_Dumper, sort_keys=False),
            "target": {"group": "operators.coreos.com", "kind": "CatalogSource", "name": name}}


CCM_HELMRELEASE = "openstack-cloud-controller-manager"


def ccm_internal_lb_patch() -> dict[str, Any]:
    """OpenStack CCM: internal load balancers (no floating IP).

    With no floating-network-id the CCM still discovers an external network
    and fails to attach a floating IP on a router-less air-gap subnet.
    ``spec.values`` is merged after ``valuesFrom``, so this wins over the
    CLI-rendered values Secret.
    """
    body = {
        "apiVersion": "helm.toolkit.fluxcd.io/v2",
        "kind": "HelmRelease",
        "metadata": {"name": CCM_HELMRELEASE, "annotations": {"opencenter/airgap": MARKER}},
        "spec": {"values": {"cloudConfig": {"loadBalancer": {"internal-lb": True}}}},
    }
    return {"patch": yaml.dump(body, Dumper=_Dumper, sort_keys=False),
            "target": {"group": "helm.toolkit.fluxcd.io", "kind": "HelmRelease", "name": CCM_HELMRELEASE}}


def object_patch(op: dict[str, Any]) -> dict[str, Any]:
    """A profile ``object_patches`` entry as a Flux Kustomization patch."""
    body = dict(op["patch"])
    body["kind"] = op["kind"]
    meta = dict(body.get("metadata") or {})
    meta["name"] = op["name"]
    meta["annotations"] = {**(meta.get("annotations") or {}), "opencenter/airgap": MARKER}
    body["metadata"] = meta
    body = {k: body[k] for k in ("apiVersion", "kind", "metadata", *[k for k in body if k not in
                                                                    ("apiVersion", "kind", "metadata")])}
    group = body["apiVersion"].split("/", 1)[0] if "/" in body["apiVersion"] else ""
    target = {"kind": op["kind"], "name": op["name"]}
    if group:
        target["group"] = group
    return {"patch": yaml.dump(body, Dumper=_Dumper, sort_keys=False), "target": target}


OIDC_CA_FILE = "airgap-oidc-provider.yaml"
OIDC_CA_SECRET = "oidc-provider-ca"


def _oidc_backend_name(host: str) -> str:
    return "oidc-" + re.sub(r"[^a-z0-9]+", "-", host.lower()).strip("-")[:50].rstrip("-")


def patch_oidc_private_ca(overlay: Path, issuer_name: str) -> list[str]:
    """Let Envoy Gateway trust a private CA for OIDC providers.

    Envoy Gateway verifies the OIDC issuer (discovery and token exchange) with
    the system CAs unless the provider has backendRefs whose TLS names a CA.
    For every overlay directory holding OIDC SecurityPolicies this adds a
    cert-manager Certificate from ``issuer_name`` (its Secret carries the CA
    as ``ca.crt``, kept current by cert-manager) and a Backend per issuer
    host, and points the policies at it. Returns changed files.
    """
    changed: list[str] = []
    for kfile in sorted(overlay.rglob("kustomization.yaml")):
        directory = kfile.parent
        hosts: set[str] = set()
        edited: dict[Path, list[Any]] = {}
        for path in sorted(directory.glob("*.yaml")):
            if path.name in ("kustomization.yaml", OIDC_CA_FILE):
                continue
            try:
                docs = load_docs(path)
            except yaml.YAMLError:
                continue
            file_changed = False
            for doc in docs:
                if not (isinstance(doc, dict) and doc.get("kind") == "SecurityPolicy"):
                    continue
                provider = ((doc.get("spec") or {}).get("oidc") or {}).get("provider") or {}
                issuer = urlsplit(provider.get("issuer", ""))
                if issuer.scheme != "https" or not issuer.hostname:
                    continue
                hosts.add(issuer.hostname)
                want = [{"group": "gateway.envoyproxy.io", "kind": "Backend",
                         "name": _oidc_backend_name(issuer.hostname)}]
                if provider.get("backendRefs") != want:
                    provider["backendRefs"] = want
                    file_changed = True
            if file_changed:
                edited[path] = docs
        if not hosts:
            continue
        for path, docs in edited.items():
            path.write_text(dump_docs(docs))
            changed.append(str(path.relative_to(overlay)))
        objects: list[dict[str, Any]] = [{
            "apiVersion": "cert-manager.io/v1",
            "kind": "Certificate",
            "metadata": {"name": OIDC_CA_SECRET, "annotations": {"opencenter/airgap": MARKER}},
            "spec": {"secretName": OIDC_CA_SECRET, "commonName": OIDC_CA_SECRET,
                     "issuerRef": {"group": "cert-manager.io", "kind": "ClusterIssuer", "name": issuer_name}},
        }]
        for host in sorted(hosts):
            objects.append({
                "apiVersion": "gateway.envoyproxy.io/v1alpha1",
                "kind": "Backend",
                "metadata": {"name": _oidc_backend_name(host), "annotations": {"opencenter/airgap": MARKER}},
                "spec": {"endpoints": [{"fqdn": {"hostname": host, "port": 443}}],
                         "tls": {"sni": host, "caCertificateRefs": [{"group": "", "kind": "Secret",
                                                                     "name": OIDC_CA_SECRET}]}},
            })
        target = directory / OIDC_CA_FILE
        text = (f"# Added by {MARKER}: Envoy Gateway trusts ClusterIssuer {issuer_name}'s CA for OIDC providers.\n"
                + dump_docs(objects))
        if not target.exists() or target.read_text() != text:
            target.write_text(text)
            changed.append(str(target.relative_to(overlay)))
        kdoc = yaml.safe_load(kfile.read_text()) or {}
        resources = kdoc.setdefault("resources", [])
        if OIDC_CA_FILE not in resources:
            resources.append(OIDC_CA_FILE)
            kfile.write_text(dump_docs([kdoc]))
            changed.append(str(kfile.relative_to(overlay)))
    return changed


def _is_ours(patch: dict[str, Any]) -> bool:
    return MARKER in str(patch.get("patch", ""))


def patch_flux_kustomization(ks: dict[str, Any], helm: dict[str, dict[str, Any]],
                             subs: dict[str, dict[str, Any]],
                             catalogs: dict[str, dict[str, Any]] | None = None,
                             ccm_owners: set[str] | None = None,
                             object_patches: list[dict[str, Any]] | None = None) -> bool:
    """Replace this tool's patches on one Flux Kustomization; return True if changed."""
    name = ks["metadata"]["name"]
    spec = ks.setdefault("spec", {})
    before = list(spec.get("patches") or [])
    patches = [p for p in before if not _is_ours(p)]
    for repo, t in sorted(helm.items()):
        if t["owners"] is None or name in t["owners"]:
            patches.append(helmrepo_patch(repo, t["url"]))
    for sub_key, s in sorted(subs.items()):
        if name in s["kustomizations"]:
            patches.append(subscription_patch(sub_key.split("/", 1)[1], s["starting_csv"]))
    for cat_key, c in sorted((catalogs or {}).items()):
        if name in c["kustomizations"]:
            patches.append(catalog_source_patch(cat_key.split("/", 1)[1], c["registry_image"]))
    if ccm_owners and name in ccm_owners:
        patches.append(ccm_internal_lb_patch())
    for op in object_patches or []:
        if name in op["kustomizations"]:
            patches.append(object_patch(op))
    if patches:
        spec["patches"] = patches
    else:
        spec.pop("patches", None)
    return patches != before


def zarf_repo_name(url: str) -> str:
    """Repository name Zarf gives a mirrored repo: ``<repo>-<crc32(host/path)>``."""
    host_path = re.sub(r"^[a-z]+://", "", url.strip()).rstrip("/").removesuffix(".git")
    return f"{host_path.rsplit('/', 1)[1]}-{zlib.crc32(host_path.encode())}"


def patch_git_repository(doc: dict[str, Any], repo_url: str, base: dict[str, Any] | None = None,
                         git_mirror: str = "", mirror_secret: str = "") -> bool:
    spec = doc.get("spec", {})
    if base and _same_repo(spec.get("url", ""), base["url"]) or (
            base and git_mirror and spec.get("url", "").startswith(git_mirror)):
        # gitops-base: the bastion Git server mirror, at the bundled commit with
        # remote kustomize resources vendored.
        before = json.dumps(doc, sort_keys=True)
        if git_mirror:
            spec["url"] = f"{git_mirror.rstrip('/')}/{zarf_repo_name(base['url'])}.git"
            spec["secretRef"] = {"name": mirror_secret}
            doc["metadata"].setdefault("labels", {}).update(ZARF_IGNORE)
        if base.get("airgap_tag"):
            spec["ref"] = {"tag": base["airgap_tag"]}
        return json.dumps(doc, sort_keys=True) != before
    if not _same_repo(spec.get("url", ""), repo_url):
        return False
    changed = spec.get("url") != repo_url
    spec["url"] = repo_url
    labels = doc["metadata"].setdefault("labels", {})
    if labels.get("zarf.dev/agent") != "ignore":
        labels.update(ZARF_IGNORE)
        changed = True
    return changed


def apply(overlay: Path, lock: dict[str, Any], registry: str, repo_url: str,
          internal_lb: bool = False, git_mirror: str = "", mirror_secret: str = "") -> tuple[list[str], list[str]]:
    """Patch the overlay in memory and on disk; return (changed files, warnings)."""
    helm = helm_targets(lock, registry)
    ccm_owners: set[str] = set()
    if internal_lb:
        ccm_owners = {ks for key, owners in (lock.get("helmrelease_owners") or {}).items()
                      if key.endswith(f"/{CCM_HELMRELEASE}") for ks in owners}
        if not ccm_owners:
            raise AirgapError("--openstack-internal-lb needs helmrelease_owners in the lock; rebuild the bundle")
    subs = lock.get("olm_subscriptions")
    warnings: list[str] = []
    if lock.get("helm_source_owners") is None:
        warnings.append("lock has no helm_source_owners (older bundle): Helm source patches go on every "
                        "Flux Kustomization")
    if subs is None:
        if lock.get("olm_pins"):
            raise AirgapError("lock pins OLM packages but has no olm_subscriptions; rebuild the bundle")
        subs = {}
    object_patches = lock.get("object_patches") or []
    for op in object_patches:
        if not op.get("kustomizations"):
            warnings.append(f"object patch {op['kind']}/{op['name']}: not created by any rendered "
                            "Kustomization; skipped")
    pins = lock.get("floating_pins") or {}
    catalogs = {k: {**c, "registry_image": registry_image(c["image"], registry, pins)}
                for k, c in (lock.get("olm_catalog_sources") or {}).items()}
    if subs and not catalogs:
        warnings.append("lock has no olm_catalog_sources (older bundle): catalog pods will be recreated "
                        "in a loop by OLM after the Zarf agent rewrites them")
    seen_ks: set[str] = set()
    changed_files: list[str] = []
    for path in sorted(overlay.rglob("*.yaml")):
        try:
            docs = load_docs(path)
        except yaml.YAMLError:
            continue  # SOPS-encrypted or non-YAML content is not ours to edit
        changed = False
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            kind, api = doc.get("kind"), str(doc.get("apiVersion", ""))
            if kind == "Kustomization" and api.startswith(FLUX_KS_API):
                seen_ks.add(doc["metadata"]["name"])
                changed |= patch_flux_kustomization(doc, helm, subs, catalogs, ccm_owners, object_patches)
            elif kind == "GitRepository":
                changed |= patch_git_repository(doc, repo_url, lock.get("gitops_base"), git_mirror, mirror_secret)
        if changed:
            path.write_text(dump_docs(docs))
            changed_files.append(str(path.relative_to(overlay)))
    for name, t in sorted(helm.items()):
        if t["owners"] is not None and t["owners"] and not t["owners"] & seen_ks:
            warnings.append(f"HelmRepository {name}: owner {sorted(t['owners'])} not in this overlay (service disabled?)")
    for key, s in sorted(subs.items()):
        if not set(s["kustomizations"]) & seen_ks:
            warnings.append(f"Subscription {key}: owner {s['kustomizations']} not in this overlay")
    return changed_files, warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--overlay", type=Path, required=True, help="applications/overlays/<cluster>")
    parser.add_argument("--lock", type=Path, required=True, help="services.lock.json from the bundle")
    parser.add_argument("--registry", required=True, help="bastion registry host:port")
    parser.add_argument("--repo-url", required=True, help="cluster GitOps repository URL Flux uses")
    parser.add_argument("--openstack-internal-lb", action="store_true",
                        help="OpenStack CCM creates internal load balancers (no floating IPs)")
    parser.add_argument("--git-mirror", metavar="URL",
                        help="Git server base URL holding the mirrored gitops-base (e.g. http://<bastion>:3000/<owner>)")
    parser.add_argument("--git-mirror-secret", default="gitops-base-mirror",
                        help="flux-system Secret with the mirror's read credential")
    parser.add_argument("--private-ca-issuer", metavar="CLUSTERISSUER",
                        help="services use certificates from this private-CA ClusterIssuer; make OIDC "
                             "providers trust it")
    args = parser.parse_args(argv)
    try:
        if not args.overlay.is_dir():
            raise AirgapError(f"{args.overlay} is not a directory")
        lock = json.loads(args.lock.read_text())
        changed, warnings = apply(args.overlay, lock, args.registry, args.repo_url, args.openstack_internal_lb,
                                  args.git_mirror or "", args.git_mirror_secret)
        if args.private_ca_issuer:
            changed += patch_oidc_private_ca(args.overlay, args.private_ca_issuer)
    except (OSError, ValueError, AirgapError) as exc:
        print(f"airgap_gitops: {exc}", file=sys.stderr)
        return 2
    for w in warnings:
        print(f"warning: {w}")
    for f in changed:
        print(f"patched {f}")
    print(f"{len(changed)} file(s) changed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
