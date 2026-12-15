# Changelog

## Unreleased

- Container image for Docker and Kubernetes, see [docs/container.md](docs/container.md).
  `UHG_MAC` gives the gateway a MAC address of its own, so UniFi doesn't mix it up with the host.
- Works on hosts that also run Tailscale or Docker. Tailscale's firewall dropped UniFi's health
  checks (the tunnel's addresses are in its `100.64.0.0/10`), Docker's the forwarded traffic.
- `uhg url` and `uhg reset-password` work on hosts without systemd.
- `update.sh`: pulls the latest version and runs the installer only if new commits arrived.
  Works from any directory; `--check`, `--force`, and `--` to pass installer options.
- Hotspot MTU: detected automatically after each hotspot join (don't-fragment probe that
  also catches networks that silently drop large packets), or set by hand in *Settings*
  (`uplink_mtu`). TCP MSS is clamped to it in both directions, and oversized non-TCP
  packets get "fragmentation needed" from the gateway. This fixes sites that load without
  their images over phone hotspots whose mobile MTU is below the tunnel's 1476.
  Thanks to the Reddit user who reported it and found that 1280 fixed it.
- `/api/settings` accepts each setting on its own.
- Installer: adds `iputils-ping` (used by the MTU probe).
- **No more "Update available" for the gateway in UniFi.** UniFi Network shows the notice
  whenever the reported firmware differs from the newest it knows, so the gateway now reports
  that version: it checks Ubiquiti's public firmware catalog once a day (newest release for
  the U5G Max), and when someone clicks *Update* in UniFi it reports the requested version
  from then on (nothing is downloaded or flashed; this also covers Early Access firmware,
  which the public catalog doesn't list). The last known version is kept across restarts.
  New settings `firmware_auto` and `firmware_check_hours`; the web UI shows the reported
  version under *Device*.

## 0.1.0 (unreleased)

First public release, under the MIT License.

- Emulates a UniFi U5G Max in failover mode: inform protocol (AES-128-GCM), adoption over L3
  inform, and the controller-created "UniFi 5G A" failover-only WAN over a GRE tunnel.
- Standby health-check answering (TCP connect, DNS, ICMP) with no hotspot connection.
- Failover detection from client demand (destination diversity and DNS names), with
  automatic learning of UniFi's health-check targets.
- On-demand hotspot join via NetworkManager, with several hotspots, priorities and directed
  probes for iOS hotspots.
- Automatic failback with a configurable disconnect delay (default 60 s).
- Web interface: dashboard with live topology, hotspots, nearby scan, activity log,
  settings; light and dark mode; mobile layout.
- First-run password setup, hashed password, sessions, sign-in throttling, CSRF and
  DNS-rebinding protection, strict CSP.
- One-command installer and uninstaller for Debian-family hosts; `uhg` admin command.
- Tested on a UDM Pro (UniFi OS 6.0.19) with a Raspberry Pi Zero 2 W and a Debian 13 VM.
