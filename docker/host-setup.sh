#!/usr/bin/env bash
# One-off host preparation, run privileged in the host's network namespace (a Kubernetes
# initContainer, or `docker run --privileged ... host-setup`). It exists so that the
# long-running container needs neither --privileged nor SYS_MODULE. Idempotent.
set -euo pipefail
. /opt/uhg/docker/lib.sh
detect_interfaces

if [ ! -e /sys/module/ip_gre ]; then
  modprobe ip_gre || die "could not load ip_gre: mount the host's /lib/modules (read-only)"
fi
sysctl -qw net.ipv4.ip_forward=1
# Replies from the internet arrive on the Wi-Fi card while the main table's default route is the
# LAN: strict reverse-path filtering would drop them, so this one interface is set to loose.
# (sysctl's key syntax breaks on interface names with dots, hence /proc.)
echo 2 > "/proc/sys/net/ipv4/conf/$WIFI/rp_filter"
log "host ready: ip_gre loaded, forwarding on, $WIFI set to loose reverse-path filtering"
