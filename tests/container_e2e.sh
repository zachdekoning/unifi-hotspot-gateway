#!/usr/bin/env bash
# End-to-end test of the container image with real Wi-Fi, DHCP and GRE (needs root, Docker, and the
# mac80211_hwsim module; on Ubuntu: linux-modules-extra-$(uname -r)). Run it in a throwaway VM: it
# works in the host's own network namespace, because that is how the container is deployed.
#
#   sudo bash tests/container_e2e.sh IMAGE
#
#  [udm] 192.168.50.1 ──veth, GRE──> [host] lan0 192.168.50.2 + container ──WPA2──> [phone] 172.20.10.1
#
# The host is made hostile on purpose: strict reverse-path filtering, and Tailscale's firewall rule
# that drops 100.64.0.0/10 (UniFi's tunnel addresses) from every interface but tailscale0. Docker
# adds a FORWARD policy of drop.
set -u
cd "$(dirname "$0")/.."
IMAGE=${1:?usage: $0 IMAGE}
SSID="Alex’s iPhone"; PSK="correct horse 9"
PASS=0; FAIL=0; W=$(mktemp -d)
ok()    { echo "  PASS: $*"; PASS=$((PASS+1)); }
bad()   { echo "  FAIL: $*"; FAIL=$((FAIL+1)); }
check() { local what=$1; shift; if "$@" >/dev/null 2>&1; then ok "$what"; else bad "$what"; fi; }
udm()   { ip netns exec udm "$@"; }
phone() { ip netns exec phone "$@"; }
api()   { curl -s -m 10 -H 'Content-Type: application/json' "$@"; }
status(){ api localhost:8088/api/status | python3 -c "import sys,json;s=json.load(sys.stdin);print($1)" 2>/dev/null; }
wait_for(){ local n=$1; shift; for _ in $(seq 1 "$n"); do "$@" >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
is_state(){ [ "$(status 's["engine"]["state"]')" = "$1" ]; }
tcp()   { udm timeout 4 python3 -c "
import socket
s=socket.create_connection(('$1',443),3); print('from '+s.recv(64).decode())" 2>/dev/null; }
run()   { docker run "$@"; }
MAIN=(--name uhg-e2e --network host --cap-drop ALL --cap-add NET_ADMIN --cap-add NET_RAW
      --cap-add NET_BIND_SERVICE -v "$W/data:/data" -e UHG_LAN=lan0)

PIDS=""
cleanup() {
  docker rm -f uhg-e2e >/dev/null 2>&1
  [ -n "$PIDS" ] && kill $PIDS 2>/dev/null
  ip netns del udm 2>/dev/null; ip netns del phone 2>/dev/null; ip link del lan0 2>/dev/null
  iptables -D INPUT -j ts-input 2>/dev/null; iptables -F ts-input 2>/dev/null; iptables -X ts-input 2>/dev/null
  rmmod mac80211_hwsim 2>/dev/null
}
trap 'cleanup; rm -rf "$W"' EXIT
cleanup

# ---------------------------------------------------------------- host, phone, UniFi gateway
for k in all default; do sysctl -qw net.ipv4.conf.$k.rp_filter=1; done
modprobe mac80211_hwsim radios=2; sleep 1
mapfile -t RADIOS < <(iw dev | awk '$1=="Interface"{print $2}' | sort)
WIFI=${RADIOS[0]}; AP=${RADIOS[1]}
MAIN+=(-e "UHG_WIFI=$WIFI")
sysctl -qw "net.ipv4.conf.$WIFI.rp_filter=1"
ip netns add phone; ip netns add udm
for n in phone udm; do ip -n $n link set lo up; done
iw phy "$(iw dev "$AP" info | awk '$1=="wiphy"{print "phy"$2}')" set netns name phone
phone ip addr add 172.20.10.1/28 dev "$AP"
for a in 1.1.1.1 93.184.216.34; do phone ip addr add $a/32 dev lo; done
cat > "$W/hostapd.conf" <<C
interface=$AP
driver=nl80211
ssid=$SSID
hw_mode=g
channel=6
wpa=2
wpa_key_mgmt=WPA-PSK
rsn_pairwise=CCMP
wpa_passphrase=$PSK
C
ip netns exec phone hostapd "$W/hostapd.conf" > "$W/hostapd.log" 2>&1 & PIDS="$PIDS $!"
sleep 2
ip netns exec phone dnsmasq -k --conf-file=/dev/null --interface="$AP" --bind-interfaces --no-resolv --no-hosts \
  --dhcp-range=172.20.10.2,172.20.10.14 --address=/#/198.51.100.7 --dhcp-leasefile="$W/leases" \
  > "$W/dnsmasq.log" 2>&1 & PIDS="$PIDS $!"
ip netns exec phone python3 -c "
import socket
s=socket.create_server(('93.184.216.34',443))
while True:
  c,a=s.accept(); c.sendall(a[0].encode()); c.close()" & PIDS="$PIDS $!"

ip link add lan0 type veth peer name eth0 netns udm
ip addr add 192.168.50.2/24 dev lan0; ip link set lan0 up
udm ip addr add 192.168.50.1/24 dev eth0; udm ip link set eth0 up
ip route add default via 192.168.50.1 dev lan0 metric 5000
udm ip tunnel add gre1 mode gre local 192.168.50.1 remote 192.168.50.2 ttl 255
udm ip addr add 100.127.125.129/31 dev gre1; udm ip link set gre1 mtu 1476 up
udm ip route add default via 100.127.125.128
iptables -N ts-input; iptables -I INPUT -j ts-input
iptables -A ts-input ! -i tailscale0 -s 100.64.0.0/10 -j DROP
iptables -P FORWARD DROP
before=$(ip -4 addr show lan0; ip -4 route show table main; cat /etc/resolv.conf)

echo "== 1. Host preparation"
mkdir -p "$W/data"
out=$(run --rm "${MAIN[@]}" "$IMAGE" 2>&1); rc=$?
[ $rc != 0 ] && grep -q host-setup <<<"$out" && ok "refuses to run on an unprepared host, and says why" || bad "rc=$rc: $out"
run --rm --privileged --network host -v /lib/modules:/lib/modules:ro -e UHG_LAN=lan0 -e "UHG_WIFI=$WIFI" "$IMAGE" host-setup \
  && ok "host-setup succeeds" || bad "host-setup failed"

echo "== 2. Start, unprivileged"
run -d "${MAIN[@]}" "$IMAGE" >/dev/null
wait_for 40 curl -sf -o /dev/null localhost:8088/favicon.svg && ok "web UI answers" \
  || { docker logs uhg-e2e; echo "RESULT: the container did not start"; exit 1; }
check "GRE tunnel is up" wait_for 10 ip link show gre1
[ "$(docker exec uhg-e2e nmcli -t -f DEVICE,STATE dev | grep -v ':unmanaged$' | cut -d: -f1 | grep -v p2p)" = "$WIFI" ] \
  && ok "NetworkManager manages only $WIFI" || bad "$(docker exec uhg-e2e nmcli dev)"
check "'uhg status' works inside the container" docker exec uhg-e2e uhg status
check "'uhg url' works without systemd" docker exec uhg-e2e uhg url

echo "== 3. Standby: UniFi's health checks get through Tailscale's firewall"
python3 -c 'import json,sys;print(json.dumps([{"ssid":sys.argv[1],"psk":sys.argv[2],"priority":10}]))' "$SSID" "$PSK" > "$W/hs.json"
api -X POST -d @"$W/hs.json" localhost:8088/api/hotspots | grep -q '"ok": true' && ok "hotspot saved" || bad "hotspot not saved"
check "state is STANDBY once a hotspot is configured" wait_for 10 is_state STANDBY
check "ICMP" udm ping -c2 -W1 -q 9.9.9.9
[ "$(udm dig +short +time=2 +tries=1 @100.127.125.128 ping.ui.com)" = 203.0.113.10 ] && ok "DNS" || bad "DNS"
check "TCP :443" udm python3 -c "import socket;socket.create_connection(('13.224.181.11',443),3)"

echo "== 4. Hotspot: real WPA2 association and DHCP"
scan_finds() { api -X POST -d '{}' localhost:8088/api/scan \
  | python3 -c 'import sys,json;sys.exit(sys.argv[1] not in [n["ssid"] for n in json.load(sys.stdin)])' "$SSID"; }
check "scan finds the phone" wait_for 5 scan_finds    # the radio's first scan outlasts one request
api -X POST -d '{"seconds":60}' localhost:8088/api/test >/dev/null
check "joins and becomes ACTIVE" wait_for 60 is_state ACTIVE
ip=$(status 's["hotspot"]["ip"]')
[ "$(status 's["hotspot"]["ssid"]')" = "$SSID" ] && ok "connected to '$SSID' as $ip" || bad "hotspot: $(status 's["hotspot"]')"
[ "$(tcp 93.184.216.34)" = "from $ip" ] && ok "client traffic leaves through the phone" || bad "traffic: '$(tcp 93.184.216.34)'"
[ "$(udm dig +short +time=2 +tries=1 @100.127.125.128 example.org)" = 198.51.100.7 ] && ok "DNS is answered by the phone" || bad "DNS via phone"

echo "== 5. The host's own network is untouched"
after=$(ip -4 addr show lan0; ip -4 route show table main | grep -v "$WIFI\|gre1"; cat /etc/resolv.conf)
[ "$before" = "$after" ] && ok "LAN address, routes and resolv.conf unchanged" || diff <(echo "$before") <(echo "$after")
[ "$before" = "$after" ] || bad "host network changed"

echo "== 6. Survives a tailscaled restart (which rebuilds its chain)"
iptables -F ts-input; iptables -A ts-input ! -i tailscale0 -s 100.64.0.0/10 -j DROP
check "accept rule is put back" wait_for 35 iptables -C ts-input -i gre1 -j ACCEPT

echo "== 7. Shutdown and restart"
docker stop -t 60 uhg-e2e >/dev/null
[ "$(docker inspect -f '{{.State.ExitCode}}' uhg-e2e)" = 0 ] && ok "clean exit" || bad "exit code $(docker inspect -f '{{.State.ExitCode}}' uhg-e2e)"
left=$(ip link show gre1 2>/dev/null; ip rule | grep -E '^100[012]:'; nft list tables | grep uhg; iptables-save | grep gre1; iw dev "$WIFI" link | grep Connected)
[ -z "$left" ] && ok "nothing left behind on the host" || bad "left behind: $left"
docker start uhg-e2e >/dev/null
check "starts again" wait_for 40 curl -sf -o /dev/null localhost:8088/favicon.svg
[ "$(status 's["hotspots_configured"]')" = 1 ] && ok "hotspots persisted in /data" || bad "hotspots lost"
docker exec uhg-e2e pkill NetworkManager
check "a dead NetworkManager ends the container, so it gets restarted" \
  wait_for 60 sh -c '[ "$(docker inspect -f "{{.State.Status}}:{{.State.ExitCode}}" uhg-e2e)" = exited:1 ]'

echo
[ $FAIL = 0 ] || docker logs --tail 80 uhg-e2e
echo "RESULT: $PASS passed, $FAIL failed"
[ $FAIL = 0 ]
