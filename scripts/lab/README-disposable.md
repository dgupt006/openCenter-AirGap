# Disposable Terraform air-gap lab

This is the repeatable, isolated replacement for rebuilding the long-lived
DFW3 lab. Terraform owns the builder, bastion, three control-plane VMs, three
worker VMs, the isolated network, security groups, key pair, bastion data
volume and floating IP, plus the six Swift containers required by services.

Kubernetes creates CSI volumes and Octavia load balancers outside Terraform.
`destroy-disposable-lab.sh` records those IDs before deleting VMs, removes
them, runs `tofu destroy`, and fails unless Terraform state and all recorded or
prefix-matched cloud resources are absent. Do not use the original
`teardown.sh` for this lab; that script rebuilds the fixed, long-lived VMs.

## Configure once

```bash
cp scripts/lab/disposable.env scripts/lab/disposable.local.env
# Set EXTERNAL_NETWORK. Override BUILDER_NETWORK or EXTERNAL_SUBNET_ID only
# when the existing connected-side OpenStack network requires it.
```

## Clean create and deployment

```bash
bash scripts/lab/create-disposable-lab.sh
LAB_ENV="$HOME/.config/opencenter-airgap-disposable/generated/lab.env" \
  bash scripts/lab/sync-to-builder.sh HEAD
LAB_ENV="$HOME/.config/opencenter-airgap-disposable/generated/lab.env" \
  bash scripts/lab/build-bundle.sh
```

Bootstrap the completely blank bastion (package, config, passwords, application
credential, per-service S3 credentials, node SSH key and pre-provisioned VIP),
then deploy with the same `LAB_ENV`:

```bash
LAB_ENV="$HOME/.config/opencenter-airgap-disposable/generated/lab.env" \
  bash scripts/lab/bootstrap-disposable.sh
LAB_ENV="$HOME/.config/opencenter-airgap-disposable/generated/lab.env" \
  bash scripts/lab/deploy-all.sh --offline
LAB_ENV="$HOME/.config/opencenter-airgap-disposable/generated/lab.env" \
  bash scripts/lab/verify.sh
```

The renderer always reads the Terraform-created Neutron network and subnet
UUIDs. `deploy-all.sh` checks both UUIDs before cluster work, preventing an
Octavia VIP from being created on the long-lived lab network even though both
networks use `10.253.0.0/24`.

## Complete destruction

```bash
bash scripts/lab/destroy-disposable-lab.sh --yes
```

Success means all of the following are true:

- Terraform state is empty.
- No `${PREFIX}` servers, networks, named volumes or Swift containers remain.
- Every CSI volume ID recorded from Kubernetes is absent.
- Every Octavia load balancer on the disposable network was deleted.

If destruction exits non-zero, do not start another create. Resolve the named
remaining resource and rerun destroy; create refuses non-empty Terraform state.

## Recovery and lessons from the first disposable run

- Resume Kubespray or Flux from the failing stage; never rebuild healthy VMs
  merely because a later deployment stage failed.
- Mirror service images before Kubernetes because Calico is required directly
  after Kubespray. The deploy script now checks those images up front.
- Keep Zarf temporary extraction and the registry on the 150 GiB bastion data
  volume; the root disk is too small.
- The bastion's isolated NIC must not own a default route. Terraform installs
  a persistent route correction service.
- Never manually `kubectl apply` a Helm-owned Secret. It can add a
  `last-applied-configuration` annotation that Flux cannot drift-correct. Make
  the GitOps change, reconcile the source, then reconcile the HelmRelease.
- Envoy Gateway does not retry failed OIDC discovery after DNS/VIP changes;
  restart the Envoy Gateway controller after the corrected DNS is available.
