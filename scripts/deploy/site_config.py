#!/usr/bin/env python3
"""Apply air-gap site values to an openCenter-cli cluster configuration.

A site file lists configuration paths (the CLI's v2 dot notation) and values.
Secrets are referenced from files instead of being written into the site file:

    set:
      opencenter.cluster.base_domain: opencenter.test
      opencenter.services.harbor.enabled: true
      secrets.harbor.s3_access_key_id: {from_json: /opt/opencenter/secrets/openstack/ec2-credentials.json, key: access}
      opencenter.infrastructure.cloud.openstack.application_credential_secret:
        {from_json: /opt/opencenter/secrets/openstack/application-credential.json, key: Secret}

The cluster configuration is the normal openCenter-cli file (created with
``opencenter cluster init``); this only fills in site-specific values so a
site can be reproduced from a reviewable, secret-free file.

Usage: site_config.py --config <cluster-config.yaml> --site <site.yaml> [--check]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import yaml


class SiteConfigError(RuntimeError):
    pass


def resolve(value: Any, base: Path) -> Any:
    """Resolve ``{from_json: file, key: k}`` / ``{from_file: file}`` references."""
    if isinstance(value, dict) and ("from_json" in value or "from_file" in value):
        path = Path(os.path.expanduser(value.get("from_json") or value["from_file"]))
        path = path if path.is_absolute() else base / path
        try:
            if "from_file" in value:
                return path.read_text().strip()
            data = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise SiteConfigError(f"cannot read secret reference {path}: {exc}") from exc
        key = value.get("key")
        if key not in data:
            raise SiteConfigError(f"key {key!r} not found in {path}")
        return data[key]
    return value


def set_path(doc: dict[str, Any], dotted: str, value: Any) -> None:
    keys = dotted.split(".")
    cursor = doc
    for key in keys[:-1]:
        nxt = cursor.get(key)
        if nxt is None:
            nxt = cursor[key] = {}
        if not isinstance(nxt, dict):
            raise SiteConfigError(f"{dotted}: {key} is not a mapping")
        cursor = nxt
    cursor[keys[-1]] = value


def get_path(doc: dict[str, Any], dotted: str) -> Any:
    cursor: Any = doc
    for key in dotted.split("."):
        if not isinstance(cursor, dict) or key not in cursor:
            return None
        cursor = cursor[key]
    return cursor


def apply(config: dict[str, Any], site: dict[str, Any], base: Path) -> list[str]:
    """Apply ``site['set']`` to ``config``; return the paths that changed."""
    changed = []
    for dotted, raw in (site.get("set") or {}).items():
        value = resolve(raw, base)
        if get_path(config, dotted) != value:
            set_path(config, dotted, value)
            changed.append(dotted)
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--site", type=Path, required=True)
    parser.add_argument("--check", action="store_true", help="report differences without writing")
    args = parser.parse_args(argv)
    try:
        config = yaml.safe_load(args.config.read_text())
        site = yaml.safe_load(args.site.read_text()) or {}
        changed = apply(config, site, args.site.resolve().parent)
    except (OSError, yaml.YAMLError, SiteConfigError) as exc:
        print(f"site_config: {exc}", file=sys.stderr)
        return 2
    for path in changed:
        secret = any(s in path for s in ("secret", "password", "token", "access_key", "key_id"))
        print(f"{'would set' if args.check else 'set'} {path}{' (secret)' if secret else ''}")
    if not args.check and changed:
        tmp = args.config.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            yaml.safe_dump(config, fh, sort_keys=False)
        os.replace(tmp, args.config)
        os.chmod(args.config, 0o600)
    print(f"{len(changed)} value(s) {'differ' if args.check else 'applied'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
