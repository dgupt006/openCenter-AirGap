"""Images that only appear at runtime (not in any rendered manifest).

* Flux controllers are installed by ``flux bootstrap``; their images are
  defined by the Flux CLI version that is bundled.
* OLM installs operators from a catalog: the Subscription's ``startingCSV``
  determines the operator bundle image and the images it deploys
  (``spec.install`` deployments and ``spec.relatedImages``).

Both are resolved at build time (connected) so the bastion never needs them
from the internet.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.request
from collections.abc import Callable, Iterable
from typing import Any

import yaml

from opencenter_build.logging import get_logger
from opencenter_build.service_render import iter_images, looks_like_image

logger = get_logger(__name__)

COMMUNITY_OPERATORS_REPO = "k8s-operatorhub/community-operators"
OPERATORHUBIO_BUNDLE_REGISTRY = "quay.io/operatorhubio"


def flux_install_images(flux_bin: str = "flux") -> set[str]:
    """Controller images ``flux bootstrap`` installs for the bundled Flux CLI."""
    proc = subprocess.run([flux_bin, "install", "--export"], capture_output=True, text=True, check=True)
    images: set[str] = set()
    for doc in yaml.safe_load_all(proc.stdout):
        if isinstance(doc, dict):
            images.update(img for img, _ in iter_images(doc, "flux"))
    return images


def flux_version(flux_bin: str = "flux") -> str:
    proc = subprocess.run([flux_bin, "version", "--client"], capture_output=True, text=True, check=True)
    match = re.search(r"v?(\d+\.\d+\.\d+)", proc.stdout)
    return match.group(1) if match else proc.stdout.strip()


def _github_get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 (https only)
        return response.read()


def fetch_community_csv(package: str, version: str, get: Callable[[str], bytes] = _github_get) -> dict[str, Any]:
    """Fetch an operator's ClusterServiceVersion from community-operators."""
    listing_url = (
        f"https://api.github.com/repos/{COMMUNITY_OPERATORS_REPO}/contents/"
        f"operators/{package}/{version}/manifests?ref=main"
    )
    entries = json.loads(get(listing_url))
    csv_entry = next((e for e in entries if e["name"].endswith(".clusterserviceversion.yaml")), None)
    if csv_entry is None:
        raise LookupError(f"no CSV for {package} {version} in {COMMUNITY_OPERATORS_REPO}")
    return yaml.safe_load(get(csv_entry["download_url"]))


def csv_images(csv: dict[str, Any]) -> set[str]:
    images = {ri["image"] for ri in csv.get("spec", {}).get("relatedImages") or [] if ri.get("image")}
    for dep in (csv.get("spec", {}).get("install", {}).get("spec", {}) or {}).get("deployments") or []:
        images.update(img for img, _ in iter_images(dep, "csv"))
    return {img for img in images if looks_like_image(img)}


def olm_subscription_images(
    subscriptions: Iterable[dict[str, Any]],
    catalog_sources: Iterable[dict[str, Any]],
    get: Callable[[str], bytes] = _github_get,
    pins: dict[str, str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Resolve images for Subscriptions that pin a ``startingCSV``.

    ``pins`` (package -> version) overrides the Subscription's startingCSV.
    The air-gap overlay applies the same pin with Manual approval, so the
    operator never upgrades past what the bundle contains.

    Only operatorhub.io catalogs are resolved automatically. Returns
    (image -> origin, warnings).
    """
    pins = pins or {}
    catalogs = {
        (c["metadata"].get("namespace"), c["metadata"]["name"]): c.get("spec", {}).get("image", "")
        for c in catalog_sources
    }
    found: dict[str, str] = {}
    warnings: list[str] = []
    for sub in subscriptions:
        spec = sub.get("spec", {})
        pkg, csv_name = spec.get("name"), spec.get("startingCSV")
        origin = f"olm/{sub['metadata'].get('namespace')}/{sub['metadata']['name']}"
        if pkg in pins:
            csv_name = f"{pkg}.v{pins[pkg].removeprefix('v')}"
            origin += " (profile pin)"
        elif spec.get("installPlanApproval") != "Manual":
            warnings.append(
                f"{origin}: installPlanApproval is {spec.get('installPlanApproval')}; OLM may upgrade past"
                f" {csv_name}. Pin {pkg} in the profile."
            )
        catalog_image = catalogs.get((spec.get("sourceNamespace"), spec.get("source")), "")
        if not csv_name:
            warnings.append(f"{origin}: no startingCSV; operator version floats with the catalog")
            continue
        if "operatorhubio" not in catalog_image:
            warnings.append(f"{origin}: catalog {catalog_image or spec.get('source')} is not operatorhub.io")
            continue
        version = csv_name.removeprefix(f"{pkg}.").removeprefix("v")
        try:
            csv = fetch_community_csv(pkg, version, get)
        except (LookupError, OSError, ValueError) as exc:
            warnings.append(f"{origin}: cannot resolve {csv_name}: {exc}")
            continue
        found[f"{OPERATORHUBIO_BUNDLE_REGISTRY}/{pkg}:v{version}"] = f"{origin} (bundle)"
        for image in csv_images(csv):
            found[image] = origin
    return found, warnings
