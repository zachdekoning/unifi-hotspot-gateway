# Changelog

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
