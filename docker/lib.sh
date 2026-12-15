# shellcheck shell=bash
# Shared by entrypoint.sh and host-setup.sh.

log() { echo "container: $*" >&2; }
die() { log "ERROR: $*"; exit 1; }

config_value() {   # $1 = key in config.json; empty if there is no config yet
  [ -f "$UHG_CONFIG" ] || return 0
  python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$UHG_CONFIG" "$1"
}

# Sets LAN and WIFI. Same order as install.sh, except that an explicit UHG_LAN/UHG_WIFI always
# wins, because for a container the environment is the declared configuration.
detect_interfaces() {
  LAN=${UHG_LAN:-$(config_value lan_iface)}
  WIFI=${UHG_WIFI:-$(config_value wifi_iface)}
  [ -n "$LAN" ] || LAN=$(ip -4 route show default | awk '{for(i=1;i<NF;i++) if($i=="dev"){print $(i+1); exit}}')
  [ -n "$WIFI" ] || WIFI=$(iw dev 2>/dev/null | awk '$1=="Interface"{print $2; exit}')
  [ -n "$LAN" ] || die "could not detect the LAN interface (no IPv4 default route); set UHG_LAN"
  [ -n "$WIFI" ] || die "no wireless interface found; set UHG_WIFI. Is this the host network namespace, on a host with a Wi-Fi card?"
  [ "$LAN" != "$WIFI" ] || die "LAN and Wi-Fi interface are the same ($LAN): the LAN link must be wired"
  [ -e "/sys/class/net/$LAN" ] || die "LAN interface $LAN does not exist here"
  [ -e "/sys/class/net/$WIFI" ] || die "Wi-Fi interface $WIFI does not exist here"
}
