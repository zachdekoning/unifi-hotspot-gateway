# Running in a container

The image is an alternative to `install.sh` for hosts that run Docker or Kubernetes. It
contains everything except the kernel parts: the daemon, and its own NetworkManager and
wpa_supplicant for the Wi-Fi card. Nothing has to be installed on the host.

The [requirements](../README.md#requirements) stay the same: a wired connection on the
UniFi LAN and a Wi-Fi card. The container works on the **host's** network interfaces, so it
runs on one specific machine, once.

## What it needs, and why

| | |
|---|---|
| Host network namespace | The GRE tunnel ends on the host's LAN address, and the Wi-Fi card lives there |
| `NET_ADMIN`, `NET_RAW` | Interfaces, routes, nftables, Wi-Fi; DHCP and ping |
| `NET_BIND_SERVICE` | The DHCP client's port 68 |
| `/data` volume | `config.json` (hotspot passwords, web password hash) and `state.json` (adoption). Keep it private |
| `host-setup`, once per boot | Runs the same image **privileged** for a moment, with the host's `/lib/modules`: loads `ip_gre`, turns on IPv4 forwarding and sets the Wi-Fi card to loose reverse-path filtering |

Don't run the main container privileged: it refuses to, because NetworkManager then
expects a udev daemon.

| variable | default | |
|---|---|---|
| `UHG_LAN` | interface of the default route | wired interface on the UniFi LAN |
| `UHG_WIFI` | first wireless interface | interface that joins the hotspot |
| `UHG_MAC` | MAC of `UHG_LAN` | MAC address the gateway reports to UniFi, see below |

If set, these override `config.json`. Everything else is configured as in
[Configuration](configuration.md), with `/data` in place of `/etc/uhg` and `/var/lib/uhg`.

## A MAC address of its own

UniFi identifies devices by MAC address. By default the gateway reports the one of the host's
LAN interface, so UniFi shows the host itself as the "U5G Max". To keep them apart, set
`UHG_MAC` to a made-up, locally administered address that nothing else on the network uses,
such as `02:` followed by five random bytes.

To UniFi, a changed address is a new device. The container drops its old adoption when it
starts with a different one: **Forget** the old U5G Max in UniFi Network, then adopt the new one.
Removing `UHG_MAC` again keeps the last address, because it is stored in `config.json`.

## The host must leave the Wi-Fi card alone

Two programs can't share the radio. If the host itself manages it (netplan, its own
NetworkManager or wpa_supplicant), exclude it there first. The host must not use Wi-Fi for
its own connection.

Ports 8088, 5399 and 9443 have to be free on the host.

## Docker

```bash
docker run --rm --privileged --network host -v /lib/modules:/lib/modules:ro \
  ghcr.io/zachdekoning/unifi-hotspot-gateway:main host-setup
```

```bash
docker run -d --name uhg --restart unless-stopped --stop-timeout 60 --network host \
  --cap-drop ALL --cap-add NET_ADMIN --cap-add NET_RAW --cap-add NET_BIND_SERVICE \
  -v uhg-data:/data ghcr.io/zachdekoning/unifi-hotspot-gateway:main
```

`host-setup` has to run again after a reboot.

## Kubernetes

Use a Deployment with one replica and the `Recreate` strategy, `hostNetwork: true`,
`dnsPolicy: Default` (so the LAN's name `unifi` resolves), a node selector for the machine
with the Wi-Fi card, and `host-setup` as a privileged init container. The namespace must
allow the `privileged` Pod Security level.

- Set `UHG_MAC` if UniFi should show the node and the gateway as
  [separate devices](#a-mac-address-of-its-own).
- **Calico:** with the default `first-found` address detection, calico-node picks the node's
  address from the first interface that has one. That must stay the LAN interface while a hotspot
  is joined: pin it with `IP_AUTODETECTION_METHOD=interface=<lan>` or `kubernetes-internal-ip`.

## Tailscale and Docker firewalls

- **Tailscale** drops `100.64.0.0/10` on every interface but its own, and UniFi's tunnel uses
  addresses from that range.
- **Docker** sets the host's forwarding policy to drop.

The gateway therefore accepts `gre1` in their `ts-input` and `DOCKER-USER` chains, and puts the
rules back within 30 seconds if either restarts. Its own rules still filter that traffic.
This needs iptables with the nftables backend (`iptables --version` says `nf_tables`), which
current distributions use. Other firewalls that block forwarding (e.g. ufw) need a rule of
your own.

The first visit to the web interface, which sets the password, has to come from the local
network: Tailscale addresses don't count as local.

## Admin commands

```bash
docker exec uhg uhg status
```

`url`, `forget` and `reset-password` work the same way. Restart the container right after
`forget` or `reset-password`.

## Testing

`tests/container_e2e.sh IMAGE` runs the image against a simulated phone (real WPA2 and DHCP
over virtual radios), a simulated UniFi gateway with a real GRE tunnel, and Tailscale's
firewall rule. Run it as root in a throwaway Linux VM.
