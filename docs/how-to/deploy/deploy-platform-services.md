---
id: deploy-platform-services
title: "Install Platform Services"
sidebar_label: Platform Services
description: Install FluxCD and connect it to the cluster configuration repository.
doc_type: how-to
audience: "field operators"
tags: [deployment, fluxcd, gitops]
---

# Install Platform Services

Run this after Kubernetes is healthy. The repository currently provides the FluxCD installation script; application-specific services are delivered through the GitOps configuration repository.

```bash
scripts/deploy/install_fluxcd.sh
```

For a non-default Git service:

```bash
scripts/deploy/install_fluxcd.sh \
  --gitea-url <gitea-url> \
  --gitea-repo cluster-config \
  --gitea-branch main \
  --gitea-username <username> \
  --gitea-password <password>
```

The script defaults to FluxCD `v2.2.0` and namespace `flux-system`; use `--flux-version` or `--namespace` to change them.

[install_fluxcd.sh](../../../scripts/deploy/install_fluxcd.sh)
