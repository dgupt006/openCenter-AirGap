---
id: verify-deployment
title: "Verify the Deployment"
sidebar_label: Verify Deployment
description: Check bastion services, Kubernetes health, and OpenCenter images after deployment.
doc_type: how-to
audience: "field operators"
tags: [deployment, verification, troubleshooting]
---

# Verify the Deployment

Run the checks in order and resolve failures before handover.

## Bastion services

```bash
sudo scripts/deploy/verify_bastion_services.sh
```

## Kubernetes health

```bash
scripts/deploy/verify_cluster_health.sh \
  --kubeconfig ~/.kube/config \
  --verbose
```

## OpenCenter images

```bash
scripts/deploy/verify_opencenter_images.sh \
  --bastion-ip <bastion-ip> \
  --registry-port 35000
```

## FluxCD

```bash
kubectl --kubeconfig ~/.kube/config get pods -n flux-system
kubectl --kubeconfig ~/.kube/config get kustomizations,gitrepositories -A
```

If a check fails, consult [Troubleshooting](../../reference/troubleshooting.md).

## Related scripts

- [verify_bastion_services.sh](../../../scripts/deploy/verify_bastion_services.sh)
- [verify_cluster_health.sh](../../../scripts/deploy/verify_cluster_health.sh)
- [verify_opencenter_images.sh](../../../scripts/deploy/verify_opencenter_images.sh)
