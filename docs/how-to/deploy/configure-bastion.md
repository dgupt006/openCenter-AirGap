---
id: configure-bastion
title: "Configure the Bastion"
sidebar_label: Configure Bastion
description: Prepare and verify the offline bastion before deploying Kubernetes.
doc_type: how-to
audience: "field operators"
tags: [deployment, bastion, offline]
---

# Configure the Bastion

Run these checks on the bastion after the AirGap package and Kubespray offline payload have been installed.

## Validate the setup

```bash
sudo INSTALL_PATH=/opt/opencenter scripts/deploy/validate_bastion_setup.sh
```

The script supports `INSTALL_PATH`, `OUTPUTS_DIR`, `VENV_PATH`, `REGISTRY_PORT`, and `NGINX_PORT` environment variables.

## Configure cluster nodes

```bash
sudo scripts/deploy/configure_nodes_offline.sh \
  --bastion-ip <bastion-ip> \
  --inventory-path /opt/opencenter/kubespray/inventory/mycluster
```

Use `--install-path` when the package is installed somewhere other than `/opt/opencenter`.

## Related scripts

- [validate_bastion_setup.sh](../../../scripts/deploy/validate_bastion_setup.sh)
- [verify_bastion_services.sh](../../../scripts/deploy/verify_bastion_services.sh)
- [configure_nodes_offline.sh](../../../scripts/deploy/configure_nodes_offline.sh)
