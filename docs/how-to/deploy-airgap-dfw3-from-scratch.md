# Deploy the DFW3 air-gap environment from scratch

The supported lab workflow creates a complete disposable environment with
Terraform, builds a fresh binary and bundle on a connected builder, transfers
and verifies that bundle over the private network, and deploys it from a blank
bastion to six disconnected Kubernetes nodes. The workflow has passed two
complete destroy/recreate cycles: 6 nodes, 43 Flux Kustomizations and 13
HelmReleases Ready, with every endpoint verified.

The short scripts in `scripts/lab/` are the source of truth. Do not manually
rebuild the fixed DFW3 VMs for a disposable-lab test, and do not use
`scripts/lab/teardown.sh` on the Terraform environment.

Where each step runs:

| Where | What |
|---|---|
| **Workstation** | Runs Terraform/OpenTofu, OpenStack CLI and every `scripts/lab/` entry point |
| **Builder VM** (connected) | Builds from the exact committed ref synced by `sync-to-builder.sh` |
| **Bastion** | Receives the checksum-verified bundle over the private network and deploys to the isolated nodes |
| **Cluster** | Three Terraform-owned control planes and three workers on the isolated network |

Times vary with OpenStack and download performance. A complete destroy,
recreate, fresh collection/build and offline deployment can exceed one hour.
Follow the logs below instead of using a fixed elapsed-time assumption.

---

## Supported disposable workflow

### 0. Configure once

Run from the repository on the workstation:

```bash
cp scripts/lab/disposable.env scripts/lab/disposable.local.env
# Edit disposable.local.env and set EXTERNAL_NETWORK. Override the connected
# builder network or external subnet only when the existing network requires it.
```

The generated environment is deliberately outside the repository:

```bash
export LAB_ENV="$HOME/.config/opencenter-airgap-disposable/generated/lab.env"
```

Keep `LAB_ENV` exported for every command after creation. Without it, the
scripts use the fixed-lab defaults.

### 1. Create all infrastructure from scratch

```bash
bash scripts/lab/create-disposable-lab.sh
export LAB_ENV="$HOME/.config/opencenter-airgap-disposable/generated/lab.env"
```

Terraform owns the builder, bastion, three controllers, three workers,
network/subnet, security groups, key pair, floating IP, 150 GiB bastion data
volume and six Swift containers. Creation refuses to continue when Terraform
state is non-empty.

### 2. Sync committed source and build a fresh bundle

```bash
bash scripts/lab/sync-to-builder.sh HEAD
bash scripts/lab/build-bundle.sh --recollect
```

`sync-to-builder.sh` uses `git archive`, so only committed code is built, and
verifies every transferred file. `--recollect` invalidates the offline-package
collection marker, rebuilds the binary and bundle, rejects stale packages,
checks the image/chart lock, verifies `SHA256SUMS`, transfers `dist/` directly
from builder to bastion, and verifies the checksums again on the bastion.

Use `bash scripts/lab/build-bundle.sh` when offline package inputs have not
changed. Use `--verify` only to validate the most recent completed build; it
does not create a new bundle.

### 3. Bootstrap the blank bastion

```bash
bash scripts/lab/bootstrap-disposable.sh
```

This installs the bastion package and creates the cluster configuration,
passwords, restricted OpenStack application credential, S3 credentials, node
SSH key and pre-provisioned API VIP. It also keeps registry and temporary Zarf
data on the 150 GiB data volume rather than the root disk.

### 4. Deploy offline and follow it live

```bash
bash scripts/lab/deploy-all.sh --offline
```

The deployment is detached on the bastion so an SSH disconnect cannot stop
it, while the workstation command follows its progress. Reattach without
starting another run:

```bash
bash scripts/lab/deploy-all.sh --follow
```

Do not recreate healthy VMs when a later stage fails. Fix the failing stage
and rerun `deploy-all.sh`; cluster and service scripts resume completed work.

### 5. Verify the result

```bash
bash scripts/lab/verify.sh
```

Success ends with `ALL CHECKS PASSED` after checking six Ready nodes, every
Flux object, all pods, Keycloak, absence of in-cluster Zarf resources, site
DNS and all HTTPS endpoints.

### 6. Logs and status

The main detached log and stage logs are on the bastion:

```bash
tail -f /tmp/lab-deploy.log
tail -f /tmp/deploy-cluster-kubespray.log
tail -f /tmp/deploy-services-*.log
```

The builder log is `/opt/opencenter/airgap-build/logs/build.log` on the
builder. To avoid `watch: Error opening terminal: unknown` through a
non-interactive SSH helper, use `tail -f`, or a polling shell loop, instead of
`watch`.

### 7. Destroy everything and prove absence

```bash
bash scripts/lab/destroy-disposable-lab.sh --yes
```

This is intentionally destructive. Before deleting VMs it records Kubernetes
CSI volume IDs and Octavia load balancers. It then destroys Terraform state,
retries volumes after detach, removes prefix-matched project resources, and
fails unless all of the following are absent:

- every Terraform resource;
- all recorded CSI volumes and disposable Octavia load balancers;
- prefix-matched servers, networks, ports, named volumes and Swift containers.

If destroy returns non-zero, resolve the resource it names and rerun destroy.
Do not start a new create until destruction succeeds; create also refuses
non-empty Terraform state.

---

## Legacy fixed-lab procedure (reference only)

The remainder describes the older, manually managed `airgap-dfw3` lab. Keep it
only for operating that existing fixed environment. It is not the supported
Terraform disposable workflow above.

## Part A: build the fixed lab manually

Skip Part A if the inputs listed in section 0 already exist. Part A creates
them: OpenStack networks, VMs, the bastion, credentials, the cluster config
and secrets.

The values below are the ones the current lab uses, read from the live
resources. Change the names, IPs and flavors for a new lab.

> **Tested vs. not yet tested.** Every Part B step was run end to end. The lab
> itself was created earlier (before these notes existed), so A.1–A.3
> reconstruct it from the live resources. Also, all builds so far ran on the
> bastion VM while it still had internet. The separate builder VM
> (`opencenter-airgap-builder-dfw3`, step 1 on a different host, then copying
> `dist/`) is the intended production shape, but it has **not** been run yet.

### A.1 Networks and security groups (workstation)

```bash
os() { openstack --os-cloud keystone-dfw3 "$@"; }
MYIP=$(curl -s https://checkip.amazonaws.com)/32

# Builder/uplink network: has a router to the internet (build + your SSH in)
os network create opencenter-airgap-builder-dfw3
os subnet create opencenter-airgap-builder-dfw3-subnet --network opencenter-airgap-builder-dfw3 \
  --subnet-range 10.254.0.0/24
os router create opencenter-airgap-builder-dfw3-router
os router set opencenter-airgap-builder-dfw3-router --external-gateway <external-network>
os router add subnet opencenter-airgap-builder-dfw3-router opencenter-airgap-builder-dfw3-subnet

# Air-gap network: NO router and NO gateway. This is what makes it disconnected.
os network create opencenter-airgap-lab-dfw3
os subnet create opencenter-airgap-lab-dfw3-subnet --network opencenter-airgap-lab-dfw3 \
  --subnet-range 10.253.0.0/24 --gateway none

# Security groups
os security group create opencenter-airgap-builder-dfw3        # SSH from you; egress allowed
os security group rule create opencenter-airgap-builder-dfw3 --ingress --protocol tcp --dst-port 22 --remote-ip $MYIP
os security group create opencenter-airgap-lab-dfw3            # everything within the air-gap subnet
os security group rule create opencenter-airgap-lab-dfw3 --ingress --remote-ip 10.253.0.0/24
```

If your public IP changes, SSH times out. Add a rule for the new IP (as on
2026-11-23).

### A.2 Keypair and VMs (workstation)

Use the bastion's deploy key as the nodes' Nova keypair. Then rebuilt nodes
accept the bastion straight away, and teardown step 2e is not needed. (The
current lab used the workstation key, which is why 2e exists.) Generate the
key on the bastion after A.3 and create the keypair from its `.pub`, or
generate it locally and copy it to the bastion as `~/.ssh/airgap_deploy`.

```bash
ssh-keygen -t ed25519 -N '' -C airgap-bastion-deploy -f ./airgap_deploy
os keypair create --public-key ./airgap_deploy.pub opencenter-airgap-nodes
os keypair create --public-key ~/.ssh/id_ed25519.pub opencenter-airgap-builder-key   # for the bastion/builder

IMG=d66260eb-ffb8-4621-a6f5-9451759d4647          # Ubuntu 24.04
LAB=$(os network show opencenter-airgap-lab-dfw3 -f value -c id)
BLD=$(os network show opencenter-airgap-builder-dfw3 -f value -c id)

# Bastion: two NICs (uplink + air-gap at 10.253.0.10) and a 150 GB data volume
os server create opencenter-airgap-bastion-dfw3 --image $IMG --flavor gp.5.2.4 \
  --key-name opencenter-airgap-builder-key \
  --nic net-id=$BLD --nic net-id=$LAB,v4-fixed-ip=10.253.0.10 \
  --security-group opencenter-airgap-builder-dfw3 --security-group opencenter-airgap-lab-dfw3 --wait
os volume create --size 150 opencenter-airgap-bastion-dfw3-data
os server add volume opencenter-airgap-bastion-dfw3 opencenter-airgap-bastion-dfw3-data
FIP=$(os floating ip create <external-network> -f value -c floating_ip_address)
os server add floating ip opencenter-airgap-bastion-dfw3 $FIP

# Nodes: air-gap network only, fixed IPs .11-.16
i=11; for n in cp0 cp1 cp2; do
  os server create opencenter-airgap-$n-dfw3 --image $IMG --flavor gp.5.4.8 --key-name opencenter-airgap-nodes \
    --nic net-id=$LAB,v4-fixed-ip=10.253.0.$i --security-group opencenter-airgap-lab-dfw3; i=$((i+1)); done
for n in wn0 wn1 wn2; do
  os server create opencenter-airgap-$n-dfw3 --image $IMG --flavor gp.5.4.16 --key-name opencenter-airgap-nodes \
    --nic net-id=$LAB,v4-fixed-ip=10.253.0.$i --security-group opencenter-airgap-lab-dfw3; i=$((i+1)); done

# Optional separate build VM (production shape; untested, see the note above)
os server create opencenter-airgap-builder-dfw3 --image $IMG --flavor gp.5.4.16 \
  --key-name opencenter-airgap-builder-key --nic net-id=$BLD --security-group opencenter-airgap-builder-dfw3
```

Then update `examples/airgap-dfw3/nodes.yaml` with the new server IDs. The
CCM matches nodes by `name`; `id` must be the server ID.

```bash
for n in cp0 cp1 cp2 wn0 wn1 wn2; do echo "$n $(os server show opencenter-airgap-$n-dfw3 -f value -c id)"; done
```

### A.3 Bastion disk layout (bastion, once)

`/opt/opencenter` holds the bundle payload, the registry and containerd data.
The root disk is too small (it filled up on 2026-11-18). Mount the data
volume, and bind-mount containerd and registry storage onto it:

```bash
lsblk                                  # the 150 GB disk, here /dev/vdc
sudo mkfs.ext4 -L oc-data /dev/vdc
sudo mkdir -p /opt/opencenter
echo "UUID=$(sudo blkid -s UUID -o value /dev/vdc) /opt/opencenter ext4 defaults,nofail 0 2" | sudo tee -a /etc/fstab
sudo mount /opt/opencenter
sudo mkdir -p /opt/opencenter/data/{containerd,registry,zarf-cache} /var/lib/containerd /var/lib/registry
cat <<'EOF' | sudo tee -a /etc/fstab
/opt/opencenter/data/containerd /var/lib/containerd none bind,x-systemd.requires-mounts-for=/opt/opencenter 0 0
/opt/opencenter/data/registry /var/lib/registry none bind,x-systemd.requires-mounts-for=/opt/opencenter 0 0
EOF
sudo mount -a && sudo chown ubuntu:ubuntu /opt/opencenter
# Deploy key for Ansible (if not generated in A.2)
[ -f ~/.ssh/airgap_deploy ] || ssh-keygen -t ed25519 -N '' -C airgap-bastion-deploy -f ~/.ssh/airgap_deploy
```

### A.4 OpenStack application credential (workstation)

This is a dedicated, restricted credential for the CCM and CSI, never your
user credential. Copy it to the bastion with mode 600.

```bash
os application credential create opencenter-airgap-dfw3 --restricted \
  --role member --role reader --role load-balancer_member --role network_member --role creator \
  -f json | python3 -c "import json,sys; d={k.lower():v for k,v in json.load(sys.stdin).items()}; \
print(json.dumps({'ID': d['id'], 'Secret': d['secret']}))" > application-credential.json
chmod 600 application-credential.json
ssh $BASTION 'mkdir -p /opt/opencenter/secrets/openstack && chmod 700 /opt/opencenter/secrets'
scp application-credential.json $BASTION:/opt/opencenter/secrets/openstack/ && rm application-credential.json
ssh $BASTION chmod 600 /opt/opencenter/secrets/openstack/application-credential.json
```

The secret is shown only once. If you lose the file, delete the credential
and create it again.

### A.5 Build the bundle and deploy the bastion package

Run step 1 (build the bundle), then step 4.1 (bastion package). The cluster
config in A.6 needs `/opt/opencenter/bin/opencenter`, which comes from the
bundle.

### A.6 Cluster config, SOPS key and service passwords (bastion)

```bash
export PATH=/opt/opencenter/bin:$PATH
# Creates ~/.config/opencenter/clusters/blueprints/airgap/airgap-dfw3/airgap-dfw3-config.yaml
# and the SOPS age key under ~/.config/opencenter/clusters/secrets/airgap/airgap-dfw3/age/
opencenter cluster init airgap-dfw3 --org airgap --region dfw3 --type openstack --base-domain opencenter.test

# Service admin passwords (referenced from site.yaml, never stored in it)
mkdir -p /opt/opencenter/secrets/{keycloak,harbor}
(umask 077
 openssl rand -hex 20 > /opt/opencenter/secrets/keycloak/admin.pw
 for p in admin registry database; do openssl rand -hex 20 > /opt/opencenter/secrets/harbor/$p.pw; done)

# Site values: domain, services, OpenStack, VIP, GitOps, passwords
install -m 644 /tmp/site.yaml /tmp/nodes.yaml /opt/opencenter/site/airgap-dfw3/   # copied in step 3c
/opt/opencenter/venv/bin/python /opt/opencenter/scripts/site_config.py \
  --config ~/.config/opencenter/clusters/blueprints/airgap/airgap-dfw3/airgap-dfw3-config.yaml \
  --site /opt/opencenter/site/airgap-dfw3/site.yaml
```

Validation fails until storage exists (A.7). That is expected here.

### A.7 Workstation copy of the config, then storage

The storage command runs on the connected side, against a copy of the config:

```bash
mkdir -p ~/.config/opencenter-airgap-ops/clusters/blueprints/airgap/airgap-dfw3
scp $BASTION:.config/opencenter/clusters/blueprints/airgap/airgap-dfw3/airgap-dfw3-config.yaml \
  ~/.config/opencenter-airgap-ops/clusters/blueprints/airgap/airgap-dfw3/
# rc08 CLI for the workstation, checksum-verified
mkdir -p ~/.local/opencenter-rc08 && cd ~/.local/opencenter-rc08
B=https://github.com/opencenter-cloud/openCenter-cli/releases/download/1.0.0-rc08
curl -sLO $B/opencenter-1.0.0-rc08-darwin-arm64 && curl -sLO $B/checksums.txt
grep " opencenter-1.0.0-rc08-darwin-arm64$" checksums.txt | shasum -a 256 -c - && chmod +x opencenter-1.0.0-rc08-darwin-arm64
```

Then run step 3a (buckets and keys; it copies the config back to the bastion)
and step 3b (VIP port). Continue with Part B from step 4.2.

---

## Part B: rebuild the legacy fixed lab

## 0. One-time inputs (already in place, kept across rebuilds)

Do not delete these during teardown:

- Bastion `~/.config/opencenter/clusters/blueprints/airgap/airgap-dfw3/airgap-dfw3-config.yaml`: the cluster config, created with `opencenter cluster init`.
- Bastion `~/.config/opencenter/clusters/secrets/airgap/airgap-dfw3/age/`: the SOPS age key.
- Bastion `/opt/opencenter/secrets/{openstack,harbor,keycloak}/`: the application credential, and the Harbor and Keycloak passwords.
- Bastion `~/.ssh/airgap_deploy`: the key Ansible uses to reach the nodes.
- Workstation `~/.config/opencenter-airgap-ops/`: a copy of the cluster config, used for the storage commands.
- Workstation `~/.local/opencenter-rc08/opencenter-1.0.0-rc08-darwin-arm64`: the rc08 CLI, checksum-verified.
- OpenStack: the VMs `opencenter-airgap-{cp0..2,wn0..2}-dfw3`, the bastion and builder VMs, the network and subnet, the app credential `opencenter-airgap-dfw3`, and the VIP port `airgap-dfw3-vrrp`.

Shell helpers used below (workstation):

```bash
os() { openstack --os-cloud keystone-dfw3 "$@"; }
OC=~/.local/opencenter-rc08/opencenter-1.0.0-rc08-darwin-arm64
REPO=~/git/openCenter-AirGap
BASTION=ubuntu@50.56.159.84
```

---

## 1. Build the bundle (build VM)

The bundle is built from the working tree of the AirGap repo. Sync it to the
build VM and **verify** the copy: a sync that is cut off silently builds stale
scripts.

```bash
# workstation
cd $REPO
rsync -a --checksum --exclude .git --exclude __pycache__ --exclude build --exclude dist \
  --exclude .venv --exclude .hypothesis src scripts profiles examples config \
  $BASTION:/opt/opencenter/airgap-build/source-v2/
for f in scripts/deploy/deploy_cluster.sh scripts/deploy/deploy_services.sh profiles/default.yaml; do
  [ "$(shasum -a 256 $f | cut -c1-16)" = "$(ssh $BASTION "sha256sum /opt/opencenter/airgap-build/source-v2/$f | cut -c1-16")" ] \
    && echo "ok $f" || echo "DIFF $f"
done
```

The build needs internet and the normal Ubuntu apt sources. On this lab VM
they are disabled so it can act as the bastion; restore them only when the
OS-package list changes (step 1a).

```bash
# build VM
cd /opt/opencenter/airgap-build/source-v2
rm -f build/.completed/organize_assets_for_zarf
nohup env PIP_CONFIG_FILE=/dev/null TMPDIR=/opt/opencenter/zarf-tmp \
  .venv/bin/opencenter-airgap build --clean > /opt/opencenter/airgap-build/logs/build.log 2>&1 &
# wait until it finishes:  pgrep -f "opencenter-airgap build" || echo done
grep -E "Build failed|Error:" -A3 /opt/opencenter/airgap-build/logs/build.log
(cd dist && sha256sum -c SHA256SUMS)
python3 -c "import json; l=json.load(open('build/services/services.lock.json')); \
print(len(l['images']),'images',len(l['charts']),'charts','errors',l['errors'],'helm',l['tools']['helm']['version'])"
# expect: 125 images, 21 charts, errors [], helm 4.3.2
```

**1a. Only when `config/offline-packages/` changes** (OS packages, e.g. for
hardening), recollect the kubespray-offline assets first:

```bash
sudo cp /etc/apt/sources.list.d/ubuntu.sources /tmp/ubuntu.sources.disabled
sudo cp /etc/apt/sources.list.d/ubuntu.sources.original /etc/apt/sources.list.d/ubuntu.sources
rm -f build/.completed/collect_kubespray_offline
# ... run the build as above, then disable the sources again:
sudo cp /tmp/ubuntu.sources.disabled /etc/apt/sources.list.d/ubuntu.sources
```

The bundle is the whole `dist/` directory (~13 GB):
- `zarf` and `zarf-init-*.tar.zst`;
- the bastion and services packages;
- `bundle.json`, `SHA256SUMS` and `artifact-manifest.json`.

In a real deployment, copy `dist/` to the bastion and run
`sha256sum -c SHA256SUMS` there. In this lab it is already on the bastion
(`/opt/opencenter/airgap-build/source-v2/dist`).

---

## 2. Tear down the existing cluster (can run during step 1)

**Irreversible:** this deletes the cluster, its volumes and its object storage.

### 2a. Record what the cluster created in OpenStack (bastion, while the cluster is up)

```bash
export KUBECONFIG=~/.config/opencenter/clusters/secrets/airgap/airgap-dfw3/kubernetes/kubeconfig.yaml
kubectl get pv -o jsonpath='{range .items[*]}{.spec.csi.volumeHandle}{"\n"}{end}' > /tmp/cinder-volumes.txt
kubectl get svc -A -o jsonpath='{range .items[?(@.spec.type=="LoadBalancer")]}{.metadata.annotations.loadbalancer\.openstack\.org/load-balancer-id}{"\n"}{end}' > /tmp/loadbalancers.txt
wc -l /tmp/cinder-volumes.txt /tmp/loadbalancers.txt
```

```bash
# workstation
scp $BASTION:/tmp/cinder-volumes.txt $BASTION:/tmp/loadbalancers.txt /tmp/
```

### 2b. Rebuild the node VMs, delete the LB and volumes (workstation)

```bash
for n in cp0 cp1 cp2 wn0 wn1 wn2; do
  os server rebuild --image d66260eb-ffb8-4621-a6f5-9451759d4647 opencenter-airgap-$n-dfw3 &
done; wait
for lb in $(cat /tmp/loadbalancers.txt); do os loadbalancer delete --cascade $lb; done
sleep 120
# detach and delete the recorded volumes (repeat until none are left)
for v in $(cat /tmp/cinder-volumes.txt); do
  st=$(os volume show $v -f value -c status 2>/dev/null) || continue
  if [ "$st" = in-use ]; then
    for s in $(os volume show $v -f json -c attachments | python3 -c "import json,sys; [print(a['server_id']) for a in json.load(sys.stdin)['attachments']]"); do
      os server remove volume $s $v; done
  else os volume delete $v; fi
done
os server list -f value -c Name -c Status | grep opencenter-airgap
```

If a server shows `ERROR` (cp1 has hit a hypervisor `libvirtError`), rebuild
it again:
`os server rebuild --image d66260eb-ffb8-4621-a6f5-9451759d4647 --wait opencenter-airgap-cp1-dfw3`.
Rebuild keeps the server IDs, ports and IPs, so `nodes.yaml` and the VIP port
stay valid.

### 2c. Delete the buckets and S3 keys (workstation)

```bash
for b in $(os container list -f value | grep -E '^airgap-dfw3-(harbor|loki|tempo|velero|etcd-backup)$'); do
  os container delete --recursive $b; done
C=~/.config/opencenter-airgap-ops/clusters/blueprints/airgap/airgap-dfw3/airgap-dfw3-config.yaml
for k in $(grep -oE '(s3_access_key_id|access_key_id|access_key): [0-9a-f]{32}' $C | awk '{print $2}' | sort -u); do
  os ec2 credentials delete $k; done   # 404s for values that are not access keys are harmless
```

### 2d. Reset the bastion runtime (bastion)

This removes everything the bundle and the deploy created. It keeps the
builder (`airgap-build`), the Zarf cache and the inputs from step 0.

> **Run it from the workstation exactly as written.** The block is sent to the
> bastion over `ssh` and refuses to run on any other host. It deletes
> `~/.kube` and `~/.venv`, which must never happen on your own machine.

```bash
# workstation
ssh $BASTION 'bash -s' <<'EOF'
set -e
[ "$(hostname)" = opencenter-airgap-bastion-dfw3 ] || { echo "not the bastion: $(hostname)"; exit 1; }
for c in registry nginx endpoint-forwarder site-dns gitea; do sudo /usr/local/bin/nerdctl rm -f $c >/dev/null 2>&1 || true; done
sudo find /opt/opencenter/data/registry /opt/opencenter/data/gitea /opt/opencenter/data/endpoints -mindepth 1 -delete
cd /opt/opencenter
sudo rm -rf bin scripts services cluster-assets offline target-scripts playbook repos \
  k8s-binaries python-wheels python-wheels-flat packages venv kubespray bastion-images zarf logs secrets/gitea
rm -rf ~/.config/opencenter/clusters/gitops/airgap ~/.config/opencenter/clusters/secrets/airgap/airgap-dfw3/kubernetes ~/.kube ~/.venv
ls /opt/opencenter   # expect: airgap-build data lost+found secrets site zarf-tmp
EOF
```

### 2e. Re-authorize the deploy key on the rebuilt nodes

Rebuilt nodes only have the Nova keypair (your workstation key). Use agent
forwarding:

```bash
# workstation (-A forwards your key so the bastion can log in to the rebuilt nodes once)
BASTION=ubuntu@50.56.159.84
ssh -A $BASTION 'bash -s' <<'EOF'
[ "$(hostname)" = opencenter-airgap-bastion-dfw3 ] || { echo "not the bastion: $(hostname)"; exit 1; }
P=$(cat ~/.ssh/airgap_deploy.pub)
for ip in 11 12 13 14 15 16; do
  h=10.253.0.$ip
  ssh-keygen -R $h >/dev/null 2>&1
  ssh -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 ubuntu@$h \
    "grep -qF \"$P\" ~/.ssh/authorized_keys || echo \"$P\" >> ~/.ssh/authorized_keys"
  echo "$h: $(ssh -o BatchMode=yes -o IdentitiesOnly=yes -i ~/.ssh/airgap_deploy ubuntu@$h hostname 2>&1)"
done
EOF
```
Expect six lines like `10.253.0.11: opencenter-airgap-cp0-dfw3`. If a node
just finished rebuilding and refuses the connection, wait a minute and rerun.

---

## 3. Connected-side preparation (workstation)

### 3a. Fresh buckets and per-service S3 keys (openCenter-cli)

```bash
for s in harbor loki tempo velero etcd-backup; do
  $OC --config-dir ~/.config/opencenter-airgap-ops --yes cluster service storage apply $s \
    --cluster airgap/airgap-dfw3 --backend s3 --s3-endpoint https://swift.api.dfw3.rackspacecloud.com \
    --os-cloud keystone-dfw3 --rotate-credentials || echo "FAILED $s (retry it)"
done
os container list -f value | grep -c '^airgap-dfw3-'   # expect 5
scp ~/.config/opencenter-airgap-ops/clusters/blueprints/airgap/airgap-dfw3/airgap-dfw3-config.yaml \
  $BASTION:.config/opencenter/clusters/blueprints/airgap/airgap-dfw3/airgap-dfw3-config.yaml
ssh $BASTION chmod 600 .config/opencenter/clusters/blueprints/airgap/airgap-dfw3/airgap-dfw3-config.yaml
```

### 3b. VIP port and allowed-address-pairs (idempotent)

These are what openCenter-cli's openstack-nova module would create for
kube-vip.

```bash
cd $REPO
scripts/deploy/openstack/prepare_preprovisioned_ports.sh --os-cloud keystone-dfw3 \
  --network 23468ac8-0bec-4f81-9355-b7efccc44535 --subnet 6cb812c8-515d-4c91-87c7-0a08681ee412 \
  --vip 10.253.0.5 --subnet-nodes 10.253.0.0/24 --subnet-pods 10.42.0.0/16 --subnet-services 10.43.0.0/16 \
  --name-prefix airgap-dfw3- \
  --control-plane opencenter-airgap-cp0-dfw3 --control-plane opencenter-airgap-cp1-dfw3 --control-plane opencenter-airgap-cp2-dfw3 \
  --worker opencenter-airgap-wn0-dfw3 --worker opencenter-airgap-wn1-dfw3 --worker opencenter-airgap-wn2-dfw3
```

### 3c. Site files

```bash
scp $REPO/examples/airgap-dfw3/site.yaml $REPO/examples/airgap-dfw3/nodes.yaml $BASTION:/tmp/
ssh $BASTION 'mkdir -p /opt/opencenter/site/airgap-dfw3 && install -m 644 /tmp/site.yaml /tmp/nodes.yaml /opt/opencenter/site/airgap-dfw3/'
```

---

## 4. Deploy (bastion, offline)

```bash
D=/opt/opencenter/airgap-build/source-v2/dist      # the bundle directory
SITE=/opt/opencenter/site/airgap-dfw3
```

**Optional, to prove the run is offline:** block internet access for the
deploying user, allowing only loopback and the air-gap subnet. Remove the
block afterwards (step 6).

```bash
U=$(id -u)
sudo iptables -N AIRGAP-EGRESS
for r in "-o lo" "-d 10.253.0.0/24" "-m conntrack --ctstate ESTABLISHED,RELATED"; do sudo iptables -A AIRGAP-EGRESS $r -j RETURN; done
sudo iptables -A AIRGAP-EGRESS -j REJECT
sudo iptables -I OUTPUT 1 -m owner --uid-owner $U -j AIRGAP-EGRESS
sudo ip6tables -I OUTPUT 1 -m owner --uid-owner $U -j REJECT
sudo ip6tables -I OUTPUT 1 -m owner --uid-owner $U -o lo -j ACCEPT
curl -m 5 https://github.com || echo blocked
```

Steps 4.1 to 4.5 take about 45–60 minutes. Run them in `tmux` or with
`nohup`, so a dropped SSH session does not stop them.

```bash
# 4.1 bastion package: tools, offline repos, Kubespray, cluster assets, deploy scripts, registry, nginx, Gitea
cd $D && sha256sum -c SHA256SUMS
./zarf package deploy zarf-package-opencenter-airgap-bastion-amd64-main.tar.zst --confirm \
  --set-variables BASTION_IP=10.253.0.10

# 4.2 site DNS and internal-endpoint forwarder (the customer's DNS and endpoints in production), GitOps repo
E=(); for h in keystone nova cinder octavia neutron glance swift; do E+=(--endpoint $h.api.dfw3.rackspacecloud.com); done
/opt/opencenter/scripts/bastion/start-endpoints.sh --bastion-ip 10.253.0.10 \
  --cluster-domain airgap-dfw3.dfw3.opencenter.test "${E[@]}"
BASTION_IP=10.253.0.10 /opt/opencenter/scripts/bastion/create-gitops-repo.sh airgap-dfw3-gitops

# 4.3 push images and gitops-base to the bastion registry and Gitea, and charts as OCI (no zarf init)
/opt/opencenter/scripts/deploy_services.sh --mirror-only --bundle $D \
  --cluster airgap/airgap-dfw3 --bastion-ip 10.253.0.10

# 4.4 Kubernetes the openCenter-cli way: inventory via the gitops-base module (OpenTofu),
#     OS hardening, Kubespray + k8s hardening, kubeconfig on the VIP, Calico (Helm 4), CoreDNS toleration
/opt/opencenter/scripts/deploy_cluster.sh --cluster airgap/airgap-dfw3 --bastion-ip 10.253.0.10 \
  --nodes $SITE/nodes.yaml --site $SITE/site.yaml
#   ends with: "cluster ready for deploy_services.sh: 6 nodes"

# 4.5 openCenter services: render, secrets sync, air-gap patch, Flux over SSH, CCM, all services,
#     keycloak InstallPlan, site DNS pointed at the Gateway, envoy-gateway restart
/opt/opencenter/scripts/deploy_services.sh --cluster airgap/airgap-dfw3 --bastion-ip 10.253.0.10 \
  --site $SITE/site.yaml --timeout 60
#   ends with: "all Flux Kustomizations and HelmReleases are Ready" and "43 Kustomizations, 13 HelmReleases"
```

All scripts are re-runnable. If one fails, fix the cause and run the same
command again. `deploy_cluster.sh` skips `cluster.yml` once every node has
joined; pass `--rerun-kubespray` to force it.

---

## 5. Verify (bastion)

```bash
export KUBECONFIG=~/.config/opencenter/clusters/secrets/airgap/airgap-dfw3/kubernetes/kubeconfig.yaml PATH=/opt/opencenter/bin:$PATH
kubectl get nodes                                              # 6 Ready
flux get all -A --status-selector ready=false                  # empty
kubectl get pods -A --no-headers | grep -vE 'Running|Completed' # empty
kubectl -n keycloak get csv                                    # keycloak-operator.v26.8.2 Succeeded
GW=$(kubectl -n envoy-gateway-system get svc -l gateway.envoyproxy.io/owning-gateway-name \
  -o jsonpath='{.items[0].status.loadBalancer.ingress[0].ip}')
dig +short @10.253.0.10 auth.airgap-dfw3.dfw3.opencenter.test   # = $GW
S=$(kubectl get clusterissuer rackspace-ca -o jsonpath='{.spec.ca.secretName}')
kubectl -n cert-manager get secret $S -o jsonpath='{.data.ca\.crt}' | base64 -d > /tmp/oc-ca.crt
D=airgap-dfw3.dfw3.opencenter.test
for h in alertmanager auth dashboard grafana harbor prometheus; do
  printf '%-13s %s\n' $h "$(curl -s --cacert /tmp/oc-ca.crt --resolve $h.$D:443:$GW -o /dev/null -w '%{http_code}' https://$h.$D/)"
done   # 302 or 200 for all; prometheus and alertmanager redirect to auth.
```

## 6. Remove the test internet block (bastion)

```bash
U=$(id -u)
sudo iptables -D OUTPUT -m owner --uid-owner $U -j AIRGAP-EGRESS
sudo iptables -F AIRGAP-EGRESS && sudo iptables -X AIRGAP-EGRESS
sudo ip6tables -D OUTPUT -m owner --uid-owner $U -j REJECT
sudo ip6tables -D OUTPUT -m owner --uid-owner $U -o lo -j ACCEPT
```

---

## Known issues seen in testing

| Symptom | Cause | Action |
|---|---|---|
| A pod stays `ContainerCreating`; events show `AttachVolume.Attach failed … failed to be attached within the allotted time` | Cloud side: Nova `compute_attach_volume Error` on a fresh Cinder volume. Seen on Loki, Harbor Redis and Tempo, on different nodes and runs. | On a fresh cluster the data is disposable. Delete the affected PVC and pod; CSI provisions a new volume. Run `flux reconcile hr <name> -n <ns> --reset --force`, then rerun only the services stage (`deploy_services.sh`, or `deploy-all.sh` to resume). Do not rebuild VMs or Kubernetes. Report it to the DFW3 cloud team. |
| A server is in `ERROR` after rebuild (`libvirtError`) | Hypervisor fault (cp1) | Rebuild that server again (2b) |
| `deploy_services.sh` reports "not Ready after 60m" | Usually the issue above, or a HelmRelease that failed while waiting on something else | `flux get all -A --status-selector ready=false`, fix the cause, `flux reconcile hr … --reset --force`, rerun 4.5 |
| `cluster service storage apply` fails with `connection reset by peer` | Transient Swift network error | Rerun the command for that service |
| The build misses OS packages (`No package matching …` during OS hardening) | The build VM lacks the Ubuntu archive sources, or the package isn't in `config/offline-packages/` | Add the package to the list and follow 1a |

Background and the reasons behind each component:
`AIRGAP_DEPLOYMENT_CHANGES.md` (in the workspace root).
