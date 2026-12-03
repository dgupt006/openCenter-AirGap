---
id: docs-home
title: "openCenter AirGap Documentation"
sidebar_label: Documentation Home
description: Documentation for building, transferring, deploying, and verifying openCenter AirGap artifacts.
doc_type: reference
---

# openCenter AirGap Documentation

This documentation covers the workflow implemented in this repository: build and verify artifacts on a connected host, transfer them to a disconnected site, deploy the bastion and Kubernetes cluster, and verify the deployment.

## Start here

- [First Deployment](tutorials/01-first-deployment.md) — end-to-end build and deployment walkthrough
- [System Requirements](reference/system-requirements.md) — host, bastion, and node requirements
- [Build Steps](reference/build-steps.md) — build phases and generated artifacts
- [Build the AirGap Package](how-to/build/build-airgap-package.md)
- [CLI Commands](reference/cli-commands.md) — command reference
- [Verify Package](how-to/verify-package.md) — package and checksum verification
- [Verify the AirGap Package](how-to/verify/verify-package.md)
- [Configure the Bastion](how-to/deploy/configure-bastion.md)
- [Deploy Kubernetes Offline](how-to/deploy/deploy-kubernetes-offline.md)
- [Install Platform Services](how-to/deploy/deploy-platform-services.md)
- [Verify the Deployment](how-to/deploy/verify-deployment.md)
- [Troubleshooting](reference/troubleshooting.md) — known operational issues

## Deployment workflow

The deployment scripts are the operational source of truth for the disconnected-site workflow:

1. [Configure nodes offline](../scripts/deploy/configure_nodes_offline.sh)
2. [Deploy Kubernetes with Kubespray](../scripts/deploy/deploy_kubespray.sh)
3. [Install FluxCD](../scripts/deploy/install_fluxcd.sh)
4. [Verify bastion services](../scripts/deploy/verify_bastion_services.sh)
5. [Verify cluster health](../scripts/deploy/verify_cluster_health.sh)

Additional checks are available through [package verification](../scripts/deploy/verify_package.sh) and [image verification](../scripts/deploy/verify_opencenter_images.sh).

## Technical reference

- [Component Manifest Schema](reference/component-manifest-schema.md)
- [Architecture Overview](explanation/architecture/architecture-overview.md)
- [Migration to the Simplified Workflow](how-to/migrate-to-simplified-workflow.md)
- [Documentation Delivery](DOCUMENTATION_DELIVERY.md)

## Contributing

See [CONTRIBUTING.md](../CONTRIBUTING.md) and the repository’s [documentation guidance](../.kiro/steering/Documentation.md) before adding or changing documentation.
