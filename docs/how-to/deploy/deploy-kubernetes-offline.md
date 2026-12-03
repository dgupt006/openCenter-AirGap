---
id: deploy-kubernetes-offline
title: "Deploy Kubernetes Offline"
sidebar_label: Deploy Kubernetes
description: Deploy the Kubernetes cluster with the offline Kubespray payload.
doc_type: how-to
audience: "field operators"
tags: [deployment, kubernetes, kubespray, offline]
---

# Deploy Kubernetes Offline

Complete [bastion configuration](configure-bastion.md) first.

## Bare-metal deployment

```bash
sudo scripts/deploy/deploy_kubespray.sh \
  --mode baremetal \
  --bastion-ip <bastion-ip> \
  --nodes <nodes-file>
```

## OpenStack deployment

```bash
sudo scripts/deploy/deploy_kubespray.sh \
  --mode openstack \
  --bastion-ip <bastion-ip> \
  --inventory-path /opt/opencenter/kubespray/inventory/mycluster
```

Use the script's `--help` output for options available in the checked-out version. The main orchestrator, `scripts/deploy/deploy.sh`, also accepts `--ssh-user`, `--cluster-name`, and flags to skip selected phases.

## Verify the cluster

```bash
scripts/deploy/verify_cluster_health.sh --kubeconfig ~/.kube/config
```

## Related scripts

- [deploy_kubespray.sh](../../../scripts/deploy/deploy_kubespray.sh)
- [deploy.sh](../../../scripts/deploy/deploy.sh)
- [verify_cluster_health.sh](../../../scripts/deploy/verify_cluster_health.sh)
