variable "cloud" { type = string }
variable "region" {
  type    = string
  default = "DFW3"
}
variable "prefix" { type = string }
variable "external_network_id" { type = string }
variable "external_network_name" { type = string }
variable "external_subnet_id" {
  type    = string
  default = ""
}
variable "builder_network_name" { type = string }
variable "image_id" { type = string }
variable "ssh_public_key" { type = string }
variable "builder_flavor" { type = string }
variable "bastion_flavor" { type = string }
variable "controller_flavor" { type = string }
variable "worker_flavor" { type = string }
variable "builder_cidr" {
  type    = string
  default = "10.254.0.0/24"
}
variable "airgap_cidr" {
  type    = string
  default = "10.253.0.0/24"
}
