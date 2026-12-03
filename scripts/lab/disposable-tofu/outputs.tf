output "bastion_floating_ip" { value = openstack_networking_floatingip_v2.bastion.address }
output "bastion_ip" { value = "10.253.0.10" }
output "bastion_management_ip" { value = openstack_compute_instance_v2.bastion.network[0].fixed_ip_v4 }
output "builder_ip" { value = "10.254.0.20" }
output "bastion_data_volume_id" { value = openstack_blockstorage_volume_v3.bastion_data.id }
output "node_ips" { value = { for k, v in local.nodes : k => v.ip } }
