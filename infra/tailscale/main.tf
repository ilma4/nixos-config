data "tailscale_device" "nas" {
  hostname = "nas"
}

resource "tailscale_device_subnet_routes" "nas" {
  device_id = data.tailscale_device.nas.node_id
  # Revoke existing approvals and keep subnet routing disabled.
  routes = []

  lifecycle {
    prevent_destroy = true
  }
}

resource "tailscale_dns_split_nameservers" "home" {
  count = var.home_dns_enabled ? 1 : 0

  domain      = "ilma4.home.arpa"
  nameservers = ["100.83.71.113"]

  lifecycle {
    prevent_destroy = true

    precondition {
      condition     = contains(data.tailscale_device.nas.addresses, "100.83.71.113")
      error_message = "Update the NAS IP in constants.nix, policy.hujson and split DNS after re-enrollment."
    }
  }
}
