---
id: verify-package
title: "Verify the AirGap Package"
sidebar_label: Verify Package
description: Verify package integrity and metadata before deployment.
doc_type: how-to
audience: "security officers, platform engineers"
tags: [verification, checksum, signature, package]
---

# Verify the AirGap Package

Verify the package on the connected build host and again after transfer to the disconnected site.

## CLI verification

```bash
opencenter-airgap verify <package> --manifest <manifest>
```

Use the generated manifest from `dist/artifact-manifest.json` when it is available. For checksum and signature-specific options, use:

```bash
opencenter-airgap verify --help
```

## Existing detailed guidance

The repository also contains the original detailed verification page at [how-to/verify-package.md](../verify-package.md). Keep both pages aligned when verification behavior changes.
