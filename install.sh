#!/usr/bin/env bash
# UniFi Hotspot Gateway (uhg) — complete host setup for any Debian-family system
# (Debian 12/13, Raspberry Pi OS, Ubuntu): a Raspberry Pi, a VM with a passed-through
# Wi-Fi card, a mini PC ... Requirements: one NIC on the UniFi LAN (bridged, not NATed)
# and one Wi-Fi card that supports station ("managed") mode.
#
#   sudo ./install.sh                     install/upgrade, enable and start
#   sudo ./install.sh --no-start          install/upgrade only
#   sudo ./install.sh --uninstall         stop and remove everything this script set up
#
# Options / environment:
#   UHG_LAN=eth0 UHG_WIFI=wlan0           override interface auto-detection (first install)
#   --keep-wifi-autoconnect               don't disable autoconnect of other Wi-Fi profiles on the
#                                         hotspot interface (they would occupy the radio)
#
# Idempotent: safe to re-run for upgrades; /etc/uhg/config.json and adoption state are kept.
set -euo pipefail
cd "$(dirname "$0")"
export PATH=$PATH:/usr/sbin:/sbin

START=1; UNINSTALL=0; KEEP_AUTOCONNECT=0
for a in "$@"; do
  case "$a" in
    --no-start) START=0 ;;
    --uninstall) UNINSTALL=1 ;;
    --keep-wifi-autoconnect) KEEP_AUTOCONNECT=1 ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "unknown option: $a"; exit 2 ;;
  esac
done
[ "$(id -u)" = 0 ] || { echo "run as root (sudo $0 $*)"; exit 1; }

PREFIX=/opt/uhg
ETC=/etc/uhg
STATE=/var/lib/uhg
UNIT=/etc/systemd/system/uhg.service
CLI=/usr/local/sbin/uhg
NM_CONF=/etc/NetworkManager/conf.d/90-uhg.conf
MODLOAD=/etc/modules-load.d/uhg.conf
MARK=$STATE/installed-by-uhg   # records what we changed, for --uninstall

if [ -t 1 ]; then B=$'\e[1m'; D=$'\e[2m'; G=$'\e[32m'; Y=$'\e[33m'; C=$'\e[36m'; R=$'\e[0m'; else B= D= G= Y= C= R=; fi
say() { echo "${C}>>${R} $*"; }

# ------------------------------------------------------------------ uninstall
if [ $UNINSTALL = 1 ]; then
  say "stopping uhg"
  systemctl disable --now uhg 2>/dev/null || true
  nft delete table inet uhg 2>/dev/null || true
  for p in 1000 1001 1002; do ip rule del pref $p 2>/dev/null || true; done
  ip link del gre1 2>/dev/null || true
  if command -v nmcli >/dev/null; then
    for c in $(nmcli -t -f NAME con show 2>/dev/null | grep '^uhg-' || true); do nmcli con delete "$c" >/dev/null || true; done
  fi
  if [ -f "$MARK" ]; then
    while read -r what arg; do
      case "$what" in
        autoconnect) nmcli con modify "$arg" connection.autoconnect yes 2>/dev/null && say "re-enabled autoconnect for $arg" || true ;;
      esac
    done < "$MARK"
  fi
  rm -f "$UNIT" "$NM_CONF" "$MODLOAD" "$CLI"
  systemctl daemon-reload
  systemctl reload NetworkManager 2>/dev/null || true
  rm -rf "$PREFIX"
  say "removed service, code and system config. Kept: $ETC (config, hotspot passwords) and $STATE."
  say "Delete them with: rm -rf $ETC $STATE   — and Forget the device in UniFi Network."
  exit 0
fi

# ------------------------------------------------------------------ packages
command -v apt-get >/dev/null || { echo "this installer supports Debian-family systems (apt) only"; exit 1; }
NM_WAS_ACTIVE=0; systemctl is-active --quiet NetworkManager 2>/dev/null && NM_WAS_ACTIVE=1
PKGS="python3 python3-cryptography network-manager nftables iproute2 iw conntrack iputils-ping"
MISSING=$(for p in $PKGS; do dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'install ok installed' || echo "$p"; done)
if [ -n "$MISSING" ]; then
  say "installing packages: $(echo $MISSING)"
  apt-get update -q
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q $MISSING
fi
python3 -c 'import sys; assert sys.version_info >= (3, 9)' || { echo "python3 >= 3.9 required"; exit 1; }

# ------------------------------------------------------------------ kernel
say "loading ip_gre (and at every boot)"
modprobe ip_gre
echo ip_gre > "$MODLOAD"

# ------------------------------------------------------------------ interfaces
CONFIGURED_WIFI=""
if [ -f "$ETC/config.json" ]; then
  CONFIGURED_WIFI=$(python3 -c "import json;print(json.load(open('$ETC/config.json')).get('wifi_iface',''))")
fi
LAN=${UHG_LAN:-$(ip -4 route show default | awk '{for(i=1;i<NF;i++) if($i=="dev"){print $(i+1); exit}}')}
WIFI=${UHG_WIFI:-${CONFIGURED_WIFI:-$(iw dev 2>/dev/null | awk '$1=="Interface"{print $2; exit}')}}
[ -n "$LAN" ] || { echo "could not detect the LAN interface (no IPv4 default route); set UHG_LAN"; exit 1; }
[ -n "$WIFI" ] || { echo "no wireless interface found (iw dev); set UHG_WIFI"; exit 1; }
[ "$LAN" != "$WIFI" ] || { echo "LAN and Wi-Fi interface are the same ($LAN): the LAN link must be wired"; exit 1; }
say "LAN interface: $LAN   Wi-Fi interface: $WIFI"

# ------------------------------------------------------------------ NetworkManager
# The hotspot is joined through NetworkManager. If NM was NOT already running this host's
# networking (e.g. systemd-networkd / ifupdown on a server or VM), restrict NM to the Wi-Fi
# card only, so installing it can never disturb the LAN configuration.
mkdir -p "$(dirname "$NM_CONF")"
[ -f /etc/NetworkManager/conf.d/90-uhg-only-wifi.conf ] && mv /etc/NetworkManager/conf.d/90-uhg-only-wifi.conf "$NM_CONF"   # early manual setups
if [ $NM_WAS_ACTIVE = 0 ] && [ ! -f "$NM_CONF" ]; then
  say "NetworkManager was not managing this host: restricting it to $WIFI only"
  printf '# written by uhg install.sh — NetworkManager manages only the hotspot Wi-Fi interface\n[keyfile]\nunmanaged-devices=except:interface-name:%s\n' "$WIFI" > "$NM_CONF"
elif [ -f "$NM_CONF" ]; then
  sed -i "s/except:interface-name:.*/except:interface-name:$WIFI/" "$NM_CONF"
fi
for f in /etc/systemd/network/*.network; do
  [ -e "$f" ] || continue
  if grep -Eq "^\s*Name\s*=.*\b($WIFI|wl\*|\*)\b" "$f"; then
    echo "   WARNING: $f (systemd-networkd) may also manage $WIFI; exclude it there"
  fi
done
systemctl enable --now NetworkManager
systemctl reload NetworkManager 2>/dev/null || true
for _ in $(seq 1 20); do nmcli -t -f DEVICE,STATE dev 2>/dev/null | grep -q "^$WIFI:" && break; sleep 0.5; done
nmcli -t -f DEVICE,STATE dev | grep -q "^$WIFI:unmanaged" && { echo "NetworkManager reports $WIFI as unmanaged; check $NM_CONF / other NM config"; exit 1; }

# Other Wi-Fi profiles that auto-join on this radio would block the hotspot.
mkdir -p "$STATE" && chmod 700 "$STATE"
if [ $KEEP_AUTOCONNECT = 0 ]; then
  nmcli -t -f NAME,TYPE,AUTOCONNECT con show 2>/dev/null | while IFS=: read -r name type auto; do
    [ "$type" = "802-11-wireless" ] && [ "$auto" = "yes" ] || continue
    case "$name" in uhg-*) continue ;; esac
    iface=$(nmcli -g connection.interface-name con show "$name" 2>/dev/null || true)
    [ -z "$iface" ] || [ "$iface" = "$WIFI" ] || continue
    nmcli con modify "$name" connection.autoconnect no && echo "autoconnect $name" >> "$MARK"
    echo "   disabled autoconnect of Wi-Fi profile '$name' (it would occupy $WIFI); --uninstall restores it"
  done
fi

# ------------------------------------------------------------------ code + config
say "installing code to $PREFIX"
rm -rf "$PREFIX.new" && mkdir -p "$PREFIX.new" && cp -r uhg "$PREFIX.new/"
rm -rf "$PREFIX" && mv "$PREFIX.new" "$PREFIX"
find "$PREFIX" -name __pycache__ -prune -exec rm -rf {} +

mkdir -p "$ETC" && chmod 700 "$ETC"
if [ ! -f "$ETC/config.json" ]; then
  # No web password here on purpose: the web UI asks the first visitor (local network only)
  # to choose one. It is stored as a PBKDF2 hash, never in plain text.
  PYTHONPATH=$PREFIX python3 -c "
from uhg.config import Config; Config(lan_iface='$LAN', wifi_iface='$WIFI').save()"
  say "created $ETC/config.json"
else
  # migrate older configs (e.g. plain-text web password -> hash) before the service starts
  PYTHONPATH=$PREFIX python3 -c "
from uhg.config import Config
c = Config.load()
c.save() if c.needs_save else None"
fi

# admin command: uhg status | url | reset-password | forget
printf '#!/bin/sh\nPYTHONPATH=%s exec /usr/bin/python3 -m uhg "$@"\n' "$PREFIX" > "$CLI"
chmod 755 "$CLI"

# nftables.service (if enabled) flushes the whole ruleset on restart; uhg re-creates its
# table on start, so make sure it starts after it.
cat > "$UNIT" <<'EOF'
[Unit]
Description=UniFi Hotspot Gateway (emulated U5G backup WAN)
After=network-online.target NetworkManager.service nftables.service
Wants=network-online.target NetworkManager.service

[Service]
Type=simple
Environment=PYTHONPATH=/opt/uhg
ExecStart=/usr/bin/python3 -m uhg run
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload

# ------------------------------------------------------------------ start + next steps
summary() {   # $1 = headline
  local urls pwset nhs adopted n line u
  urls=$(PYTHONPATH=$PREFIX python3 -m uhg url 2>/dev/null || true)
  read -r pwset nhs < <(python3 -c "import json;c=json.load(open('$ETC/config.json'));print(int(bool(c.get('web_password_hash') or c.get('web_password'))), len(c.get('hotspots',[])))")
  adopted=0; [ -f "$STATE/state.json" ] && grep -q '"authkey"' "$STATE/state.json" && adopted=1
  line="──────────────────────────────────────────────────────────────────────"
  echo
  echo "${G}${line}${R}"
  echo "  ${B}UniFi Hotspot Gateway is $1${R}"
  echo "${G}${line}${R}"
  echo
  echo "  ${B}Configure it in your browser:${R}"
  for u in $urls; do echo "      ${B}${C}$u${R}"; done
  echo
  echo "  ${B}Next steps${R}"
  n=1
  if [ "$pwset" = 0 ]; then
    echo "   $n. Open the address above and ${B}choose a password${R}."
    echo "      ${Y}Until you do, anyone on your local network can change its settings.${R}"
    n=$((n+1))
  else
    echo "   ${G}✓${R} Web password is set ${D}(forgot it? sudo uhg reset-password)${R}"
  fi
  if [ "$adopted" = 0 ]; then
    echo "   $n. In UniFi Network → ${B}UniFi Devices${R}, click ${B}Adopt${R} on the new \"U5G Max\"."
    echo "      ${D}UniFi then adds a hidden failover-only WAN (\"UniFi 5G A\") through this gateway.${R}"
    n=$((n+1))
  else
    echo "   ${G}✓${R} Adopted in UniFi Network"
  fi
  if [ "$nhs" = 0 ]; then
    echo "   $n. On the ${B}Hotspots${R} page, add your phone's or tablet's Personal Hotspot."
    n=$((n+1))
  else
    echo "   ${G}✓${R} $nhs hotspot(s) configured"
  fi
  echo "   $n. On the ${B}Dashboard${R}, press ${B}Test Failover${R} to check the hotspot works."
  echo
  echo "  ${D}Logs: journalctl -u uhg -f   Status: sudo uhg status   Remove: sudo $(pwd)/install.sh --uninstall${R}"
  echo
}

if [ $START = 1 ]; then
  systemctl enable --quiet uhg
  systemctl restart uhg
  # wait until the web UI answers, so the address we print works right away
  PORT=$(python3 -c "import json;print(json.load(open('$ETC/config.json')).get('web_port',8088))")
  up=0
  for _ in $(seq 1 40); do
    python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:$PORT/api/session',timeout=1)" 2>/dev/null && { up=1; break; }
    sleep 0.5
  done
  if [ $up = 1 ]; then
    summary "installed and running"
  else
    echo "${Y}!! uhg has not answered on port $PORT yet. Check: journalctl -u uhg -n 50${R}"
    summary "installed (service still starting)"
  fi
else
  summary "installed (not started: sudo systemctl enable --now uhg)"
fi
