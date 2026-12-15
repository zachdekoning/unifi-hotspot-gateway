#!/usr/bin/env bash
# run         start D-Bus, wpa_supplicant and NetworkManager (Wi-Fi card only), then uhg
# host-setup  prepare the host once, privileged (see host-setup.sh)
# status|url|forget|reset-password   the uhg admin command
set -euo pipefail
. /opt/uhg/docker/lib.sh

case "${1:-run}" in
  run) ;;
  host-setup) exec /opt/uhg/docker/host-setup.sh ;;
  status|url|forget|reset-password) exec uhg "$@" ;;
  *) exec "$@" ;;
esac

# ------------------------------------------------------------------ preflight
detect_interfaces
log "LAN interface: $LAN   Wi-Fi interface: $WIFI"
conf=/proc/sys/net/ipv4
[ -e /sys/module/ip_gre ] && [ "$(cat $conf/ip_forward)" = 1 ] \
  || die "host is not prepared: run this image once with 'host-setup' (privileged) first"
# The kernel uses the higher of the two values; 1 = strict would drop the hotspot's replies.
all=$(cat $conf/conf/all/rp_filter) wifi=$(cat "$conf/conf/$WIFI/rp_filter")
[ "$((all > wifi ? all : wifi))" != 1 ] \
  || die "$WIFI has strict reverse-path filtering: run this image once with 'host-setup' (privileged) first"
# With a writable /sys NetworkManager waits for udev, which a container doesn't have.
[ ! -w /sys ] || die "/sys is writable: don't run this container privileged, use NET_ADMIN + NET_RAW"

# ------------------------------------------------------------------ config
umask 077
python3 - "$LAN" "$WIFI" <<'PY'
import os, sys
from dataclasses import asdict
from uhg.config import CONFIG_PATH, Config, State, set_device_mac
from uhg.sysinfo import iface_mac
cfg = Config.load()
before = asdict(cfg)
cfg.lan_iface, cfg.wifi_iface = sys.argv[1:]
if mac := os.environ.get("UHG_MAC"):
    try:
        if set_device_mac(cfg, State(), mac, cfg.device_mac or iface_mac(cfg.lan_iface)):
            print(f"container: device MAC is now {cfg.device_mac}: adopt the gateway in UniFi Network", file=sys.stderr)
    except ValueError as e:
        sys.exit(f"container: ERROR: UHG_MAC: {e}")
if not CONFIG_PATH.exists() or cfg.needs_save or asdict(cfg) != before:
    cfg.save()
PY
mkdir -p /etc/NetworkManager/conf.d
printf '[keyfile]\nunmanaged-devices=except:interface-name:%s\n' "$WIFI" > /etc/NetworkManager/conf.d/90-uhg.conf

# ------------------------------------------------------------------ helpers
mkdir -p /run/dbus /run/NetworkManager
rm -f /run/dbus/system_bus_socket /run/NetworkManager/NetworkManager.pid
wait_for() {   # $1 = what, rest = command
  local what=$1; shift
  for _ in $(seq 1 60); do "$@" >/dev/null 2>&1 && return 0; sleep 0.5; done
  die "$what did not come up"
}
wifi_managed() { nmcli -t -f DEVICE,STATE dev | grep "^$WIFI:" | grep -qvE ':(unmanaged|unavailable)'; }

declare -A NAME
dbus-daemon --config-file=/opt/uhg/docker/dbus.conf --nofork --nopidfile & DBUS=$!; NAME[$DBUS]=dbus-daemon
wait_for dbus-daemon test -S /run/dbus/system_bus_socket
wpa_supplicant -u & WPA=$!; NAME[$WPA]=wpa_supplicant
NetworkManager --no-daemon & NM=$!; NAME[$NM]=NetworkManager
wait_for "NetworkManager (managing $WIFI; is the radio blocked by rfkill?)" wifi_managed

# ------------------------------------------------------------------ uhg
uhg run & UHG=$!; NAME[$UHG]=uhg
stopping=0
trap 'stopping=1; kill -TERM $UHG 2>/dev/null' TERM INT

# If any process dies, stop the rest and let the container runtime restart everything. uhg goes
# first in every case: it still needs NetworkManager to leave the hotspot.
set +e
wait -n -p gone "$DBUS" "$WPA" "$NM" "$UHG"; rc=$?
if [ $stopping = 0 ]; then
  log "${NAME[$gone]} exited unexpectedly (status $rc)"
  kill -TERM "$UHG" 2>/dev/null
  rc=1
fi
while kill -0 "$UHG" 2>/dev/null; do wait "$UHG"; done   # a second signal interrupts wait
wait "$UHG"; status=$?
[ $stopping = 0 ] || rc=$status
kill -TERM "$NM" "$WPA" 2>/dev/null; wait "$NM" "$WPA"
kill -TERM "$DBUS" 2>/dev/null; wait "$DBUS"
exit "$rc"
