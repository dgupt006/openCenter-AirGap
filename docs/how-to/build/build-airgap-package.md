---
id: build-airgap-package
title: "Build the AirGap Package"
sidebar_label: Build AirGap Package
description: Build and verify an openCenter AirGap package on a connected host.
doc_type: how-to
audience: "platform engineers"
tags: [build, package, airgap]
---

# Build the AirGap Package

Build the package on a connected host, then transfer the generated artifacts to the disconnected site.

## Prerequisites

Review [System Requirements](../../reference/system-requirements.md). The build requires Python 3.12+, Podman or Docker, Git, Zarf, and at least 50 GB of free disk space.

## Build

```bash
opencenter-airgap init
opencenter-airgap build
```

For a repeat build with existing downloaded assets:

```bash
opencenter-airgap build --skip-download
```

The build produces the package and verification artifacts in `dist/`. See [Build Steps](../../reference/build-steps.md) for build phases, options, and expected outputs.

## Verify before transfer

```bash
opencenter-airgap verify dist/zarf-package-*.tar.zst \
  --manifest dist/artifact-manifest.json
```

See [Verify the Package](../verify/verify-package.md) for checksum, signature, and manifest verification.
