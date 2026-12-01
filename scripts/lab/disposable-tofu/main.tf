data "openstack_networking_network_v2" "builder" { name = var.builder_network_name }
resource "openstack_networking_network_v2" "airgap" {
  name = "${var.prefix}-lab"
}
resource "openstack_networking_subnet_v2" "airgap" {
  name        = "${var.prefix}-lab-subnet"
  network_id  = openstack_networking_network_v2.airgap.id
  cidr        = var.airgap_cidr
  enable_dhcp = false
}
resource "openstack_networking_secgroup_v2" "builder" { name = "${var.prefix}-builder" }
resource "openstack_networking_secgroup_rule_v2" "builder_ssh" {
  direction         = "ingress"
  ethertype         = "IPv4"
  protocol          = "tcp"
  port_range_min    = 22
  port_range_max    = 22
  remote_ip_prefix  = "0.0.0.0/0"
  security_group_id = openstack_networking_secgroup_v2.builder.id
}
resource "openstack_networking_secgroup_v2" "airgap" { name = "${var.prefix}-lab" }
resource "openstack_networking_secgroup_rule_v2" "airgap_internal" {
  description       = "Allow all cluster and bastion traffic inside the air-gap subnet"
  direction         = "ingress"
  ethertype         = "IPv4"
  remote_ip_prefix  = var.airgap_cidr
  security_group_id = openstack_networking_secgroup_v2.airgap.id
}
resource "openstack_compute_keypair_v2" "lab" {
  name       = "${var.prefix}-key"
  public_key = file(var.ssh_public_key)
}
locals {
  nodes = merge(
    { for i in range(3) : "cp${i}" => { ip = "10.253.0.${11 + i}", flavor = var.controller_flavor } },
    { for i in range(3) : "wn${i}" => { ip = "10.253.0.${14 + i}", flavor = var.worker_flavor } }
  )
  object_containers = toset([
    "harbor",
    "loki",
    "tempo",
    "mimir",
    "etcd-backup",
    "velero",
  ])
}

# These are runtime prerequisites, not outputs of the Kubernetes deployment.
# Keeping them in the same state ensures a fresh lab has every bucket before
# Flux starts, and force_destroy makes the disposable destroy truly complete.
resource "openstack_objectstorage_container_v1" "services" {
  for_each      = local.object_containers
  name          = "${var.prefix}-${each.key}"
  force_destroy = true
}

resource "openstack_compute_instance_v2" "bastion" {
  name            = "${var.prefix}-bastion"
  config_drive    = true
  flavor_name     = var.bastion_flavor
  image_id        = var.image_id
  key_pair        = openstack_compute_keypair_v2.lab.name
  security_groups = [openstack_networking_secgroup_v2.builder.name, openstack_networking_secgroup_v2.airgap.name]
  network {
    uuid        = data.openstack_networking_network_v2.builder.id
    fixed_ip_v4 = "10.254.0.10"
  }
  network {
    uuid        = openstack_networking_network_v2.airgap.id
    fixed_ip_v4 = "10.253.0.10"
  }
  # Rackspace's generated netplan gives the static air-gap NIC an unqualified
  # default route.  On this dual-homed host that route can win over DHCP and
  # strand the endpoint forwarder.  Keep the air-gap NIC strictly on-link;
  # public/cloud API traffic must leave through the builder NIC.
  user_data = <<-CLOUD_CONFIG
    #cloud-config
    packages:
      - python3-venv
      - rsync
    # This is an intentionally disposable, deterministic offline lab. Prevent
    # background package jobs from racing the bundled package installation.
    bootcmd:
      - [systemctl, disable, --now, apt-daily.timer, apt-daily-upgrade.timer]
    write_files:
      - path: /usr/local/sbin/opencenter-fix-bastion-routes
        permissions: '0755'
        owner: root:root
        content: |
          #!/bin/sh
          set -eu
          airgap_if=$(ip -o -4 addr show | awk '$4 == "10.253.0.10/24" {print $2; exit}')
          [ -n "$airgap_if" ]
          while ip route show default dev "$airgap_if" | grep -q '^default '; do
            ip route del default dev "$airgap_if"
          done
      - path: /etc/systemd/system/opencenter-bastion-routes.service
        permissions: '0644'
        owner: root:root
        content: |
          [Unit]
          Description=Keep the air-gap bastion uplink on the management NIC
          Wants=network-online.target
          After=network-online.target

          [Service]
          Type=oneshot
          ExecStart=/usr/local/sbin/opencenter-fix-bastion-routes
          RemainAfterExit=yes

          [Install]
          WantedBy=multi-user.target
    runcmd:
      - [systemctl, disable, --now, apt-daily.timer, apt-daily-upgrade.timer]
      - [systemctl, daemon-reload]
      - [systemctl, enable, --now, opencenter-bastion-routes.service]
  CLOUD_CONFIG
}
resource "openstack_compute_instance_v2" "builder" {
  name            = "${var.prefix}-builder"
  config_drive    = true
  flavor_name     = var.builder_flavor
  image_id        = var.image_id
  key_pair        = openstack_compute_keypair_v2.lab.name
  security_groups = [openstack_networking_secgroup_v2.builder.name]
  network {
    uuid        = data.openstack_networking_network_v2.builder.id
    fixed_ip_v4 = "10.254.0.20"
  }
}
resource "openstack_compute_instance_v2" "nodes" {
  for_each        = local.nodes
  name            = "${var.prefix}-${each.key}"
  config_drive    = true
  flavor_name     = each.value.flavor
  image_id        = var.image_id
  key_pair        = openstack_compute_keypair_v2.lab.name
  security_groups = [openstack_networking_secgroup_v2.airgap.name]
  network {
    uuid        = openstack_networking_network_v2.airgap.id
    fixed_ip_v4 = each.value.ip
  }
}
resource "openstack_blockstorage_volume_v3" "bastion_data" {
  name = "${var.prefix}-bastion-data"
  size = 150
}
resource "openstack_compute_volume_attach_v2" "bastion_data" {
  instance_id = openstack_compute_instance_v2.bastion.id
  volume_id   = openstack_blockstorage_volume_v3.bastion_data.id
}
resource "openstack_networking_floatingip_v2" "bastion" {
  pool      = var.external_network_name
  subnet_id = var.external_subnet_id != "" ? var.external_subnet_id : null
}
resource "openstack_compute_floatingip_associate_v2" "bastion" {
  floating_ip = openstack_networking_floatingip_v2.bastion.address
  instance_id = openstack_compute_instance_v2.bastion.id
}
