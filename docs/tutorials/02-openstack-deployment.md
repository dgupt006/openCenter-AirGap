---
id: openstack-airgap-deployment
title: "OpenStack Air-Gap Deployment"
sidebar_label: OpenStack Air-Gap Deployment
description: Create, deploy, verify, and completely destroy the disposable OpenStack air-gap lab.
doc_type: tutorial
audience: "platform engineers, field operators"
tags: [tutorial, openstack, air-gap, terraform, kubespray]
---

# OpenStack Air-Gap Deployment Runbook

Use the disposable Terraform workflow in `scripts/lab`. It creates the builder,
bastion, three control-plane VMs, three worker VMs, isolated network, security
groups, SSH key pair, bastion data volume, floating IP, and service object-store
containers. Do not create these resources manually with `openstack server create`.

The former `opencenter-airgap-*-dfw3` inventory and its floating IPs were a
snapshot of the long-lived lab. They are not inputs to this workflow and must
not be copied into a new deployment.

## Address and flavor configuration

Terraform deliberately assigns stable private addresses because the offline
inventory, routing, DNS, repositories, registry, and Kubernetes configuration
refer to them:

| Purpose | Disposable name | Private address | Default flavor |
|---|---|---:|---|
| Builder | `${PREFIX}-builder` | `10.254.0.20` | `gp.5.4.16` |
| Bastion | `${PREFIX}-bastion` | `10.254.0.10`, `10.253.0.10` | `gp.5.2.4` |
| Control plane 0-2 | `${PREFIX}-cp0` through `${PREFIX}-cp2` | `10.253.0.11-13` | `gp.5.4.8` |
| Worker 0-2 | `${PREFIX}-wn0` through `${PREFIX}-wn2` | `10.253.0.14-16` | `gp.5.4.16` |

The bastion floating IP is allocated by OpenStack on every create and is not
hard-coded. The builder has no floating IP; scripts reach it over the existing
connected network, optionally through `ACCESS_JUMP`.

These flavors are configurable defaults. Override `BUILDER_FLAVOR`,
`BASTION_FLAVOR`, `CONTROL_PLANE_FLAVOR`, and `WORKER_FLAVOR` in
`scripts/lab/disposable.local.env`; the create script passes them to Terraform.
`AIRGAP_CIDR`, `BUILDER_CIDR`, and `VIP` are configuration values, although
changing the CIDRs currently also requires updating fixed host assignments in
`scripts/lab/disposable-tofu/main.tf`.

Always consume the live Terraform-generated values from
`$STATE_DIR/generated/lab.env` and the generated inventory. Never paste
addresses from an earlier run.

## 1. Configure the workstation

Required tools are OpenTofu, the OpenStack CLI, Git, SSH, and `rsync`.

```bash
openstack --os-cloud keystone-dfw3 token issue >/dev/null
tofu version
test -r "$HOME/.ssh/id_ed25519.pub"
cp scripts/lab/disposable.env scripts/lab/disposable.local.env
${EDITOR:-vi} scripts/lab/disposable.local.env
```

Replace `EXTERNAL_NETWORK=REPLACE_ME`, `BUILDER_NETWORK=REPLACE_ME` and
`IMAGE=REPLACE_ME` with resources from your OpenStack project. Put one-off
overrides only in the ignored `disposable.local.env` file.

## 2. Create the complete lab with Terraform

```bash
bash scripts/lab/create-disposable-lab.sh
export LAB_ENV="$HOME/.config/opencenter-airgap-disposable/generated/lab.env"
```

The create script refuses to proceed with non-empty Terraform state. Inspect
the actual values after creation:

```bash
sed -n '1,200p' "$LAB_ENV"
tofu -chdir=scripts/lab/disposable-tofu output
openstack --os-cloud keystone-dfw3 server list \
  --name opencenter-airgap-disposable
```

## 3. Build a fresh binary and bundle

Sync the exact checked-out revision and force fresh bundle collection:

```bash
LAB_ENV="$LAB_ENV" bash scripts/lab/sync-to-builder.sh HEAD
LAB_ENV="$LAB_ENV" bash scripts/lab/build-bundle.sh --recollect
```

The build script installs its recorded prerequisites, builds the CLI from the
synced source, and creates the bundle on the builder. Follow the log paths it
prints instead of starting an unrecorded manual build.

## 4. Bootstrap and deploy

```bash
LAB_ENV="$LAB_ENV" bash scripts/lab/bootstrap-disposable.sh
LAB_ENV="$LAB_ENV" bash scripts/lab/deploy-all.sh --offline
```

If a stage fails, fix the cause and resume that stage. Do not rebuild healthy
VMs merely because Kubespray, Flux, or service reconciliation failed.

## 5. Verify

```bash
LAB_ENV="$LAB_ENV" bash scripts/lab/verify.sh
```

Deployment is complete only when nodes, Flux objects, pods, operator checks,
DNS, and every published endpoint pass verification.

## 6. Completely destroy the disposable lab

Use the disposable destroy script, not the legacy fixed-lab teardown script:

```bash
bash scripts/lab/destroy-disposable-lab.sh --yes
```

Before deleting VMs, it records Kubernetes-created CSI volumes and Octavia
load balancers. It removes them, runs `tofu destroy`, and verifies the absence
of Terraform state, `${PREFIX}` servers, networks, named volumes, Swift
containers, recorded CSI volumes, and disposable-network load balancers.

A non-zero exit is a failed teardown. Resolve the named remaining resource and
rerun destroy before creating another lab.

## Further operational detail

See `scripts/lab/README-disposable.md` for recovery and resource ownership.
See `docs/how-to/deploy-airgap-dfw3-from-scratch.md` for the complete sequence.
The manually provisioned DFW3 lab is legacy and is not the model for new runs.
