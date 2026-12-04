# Deploy the AirGap environment from scratch

This is the supported workflow for creating, building, deploying, verifying,
and destroying a complete disposable AirGap environment. It uses the scripts
in `scripts/lab/`; those scripts are the source of truth for the implementation.

The workflow creates all infrastructure from scratch: builder, bastion, six
Kubernetes nodes, networks, security groups, key pair, bastion data volume,
Swift containers, CSI volumes, and Octavia load balancers. It does not reuse
configuration, secrets, SSH keys, or cluster resources from an earlier run.

Do not use the old manual teardown procedure. To clean up this environment,
use only `destroy-disposable-lab.sh --yes`.

## Where each step runs

| Where | What |
|---|---|
| Workstation | Runs Terraform/OpenTofu, OpenStack CLI, and the lab scripts |
| Builder VM | Builds the exact committed source and collects the offline bundle |
| Bastion | Receives and verifies the bundle, then deploys it to the isolated nodes |
| Cluster | Runs on three control-plane and three worker VMs |

## 1. Configure the disposable lab

Run from the repository on the workstation:

```bash
cp scripts/lab/disposable.env scripts/lab/disposable.local.env
# Edit disposable.local.env and set EXTERNAL_NETWORK.
```

Set the generated environment and keep it exported for every following command:

```bash
export LAB_ENV="$HOME/.config/opencenter-airgap-disposable/generated/lab.env"
```

Without `LAB_ENV`, the scripts do not use the generated disposable inventory.

## 2. Create all infrastructure

```bash
bash scripts/lab/create-disposable-lab.sh
```

Creation refuses to continue when Terraform state is non-empty. It writes the
generated inventory and `lab.env` under
`$HOME/.config/opencenter-airgap-disposable/generated/`.

## 3. Sync source and build a fresh offline bundle

```bash
bash scripts/lab/sync-to-builder.sh HEAD
bash scripts/lab/build-bundle.sh --recollect
```

`sync-to-builder.sh` transfers only committed source and verifies the files on
the builder. `--recollect` rebuilds the binary and offline package collection,
checks the image and chart lock, verifies checksums, and transfers the verified
packages to the bastion.

## 4. Bootstrap the blank bastion

```bash
bash scripts/lab/bootstrap-disposable.sh
```

Bootstrap installs the bastion package and creates new cluster configuration,
passwords, application credentials, service storage credentials, the node SSH
key, and the API VIP.

## 5. Deploy offline

```bash
bash scripts/lab/deploy-all.sh --offline
```

The deployment is detached on the bastion while the workstation follows its
progress. If the connection is interrupted, resume monitoring with:

```bash
bash scripts/lab/deploy-all.sh --follow
```

If a later stage fails, fix that stage and rerun the command. Completed stages
are reused; healthy VMs do not need to be recreated.

## 6. Verify the deployment

```bash
bash scripts/lab/verify.sh
```

Success ends with `ALL CHECKS PASSED` after checking the nodes, Flux resources,
pods, Keycloak, site DNS, and service endpoints.

## 7. Monitor logs

The main deployment log and stage logs are on the bastion:

```bash
tail -f /tmp/lab-deploy.log
tail -f /tmp/deploy-cluster-kubespray.log
tail -f /tmp/deploy-services-*.log
```

The builder log is `/opt/opencenter/airgap-build/logs/build.log` on the builder.
Use `tail -f` instead of `watch` through non-interactive SSH sessions.

## 8. Destroy everything

When the test is complete:

```bash
bash scripts/lab/destroy-disposable-lab.sh --yes
```

This is intentionally destructive. It records and removes Kubernetes-created
CSI volumes and Octavia load balancers, destroys the Terraform-managed
infrastructure, removes prefix-matched project resources, and verifies that
the disposable resources are absent.

If destruction fails, resolve the named remaining resource and rerun the same
command. Do not start a new create until destruction succeeds.

## Related documentation

- [`scripts/lab/README-disposable.md`](../../../scripts/lab/README-disposable.md) — short command reference
- [`docs/how-to/build/build-airgap-package.md`](../build/build-airgap-package.md) — package build details
- [`docs/how-to/verify/verify-package.md`](../verify/verify-package.md) — package verification
- [`docs/how-to/deploy/verify-deployment.md`](verify-deployment.md) — deployment verification details
- [`docs/reference/troubleshooting.md`](../../reference/troubleshooting.md) — troubleshooting
