#!/usr/bin/env bash
# End-to-end datapath/state-machine test in network namespaces (needs root).
#
#  [udm] udm0 100.127.125.129/31 ──veth──> [gw] gre1 100.127.125.128/31   (stands in for GRE)
#                                           [gw] wlan0 172.20.10.2/28 ──veth──> [inet] hs0 172.20.10.1/28
#  [inet] "internet": TCP :443 echo servers on 13.224.181.{11,64,76,82} (UniFi health-check CDN,
#         as captured on a real UDM Pro), 93.184.216.34, 151.101.1.1, 104.16.0.1; 1.1.1.1 pingable;
#         hotspot DNS on 172.20.10.1:53 answering everything with 198.51.100.7;
#         bulk TCP server on 93.184.216.34:8080 (GET/PUT n bytes).
#  The hotspot path silently drops IPv4 packets over 1400 bytes in both directions, like a
#  cellular network with a small MTU whose "fragmentation needed" messages never arrive
#  (a PMTU black hole). gre1/udm0 have UniFi's 1476.
#
# Reproduces the real UDM behaviour seen on hardware: in normal operation the UDM sends
# TCP SYN bursts to a few CDN addresses (one /24) every ~30 s and asks the tunnel peer
# (100.127.125.128:53) for ping.ui.com. Real failover = many destination networks + DNS names.
set -u
cd "$(dirname "$0")/.."
PASS=0; FAIL=0
ok()   { echo "  PASS: $*"; PASS=$((PASS+1)); }
bad()  { echo "  FAIL: $*"; FAIL=$((FAIL+1)); }
udm()  { ip netns exec udm "$@"; }
gw()   { ip netns exec gw "$@"; }
inet() { ip netns exec inet "$@"; }
status(){ gw curl -s localhost:8088/api/status; }
state(){ status | python3 -c 'import sys,json;print(json.load(sys.stdin)["engine"]["state"])'; }
wait_state(){ for _ in $(seq 1 ${2:-40}); do [ "$(state)" = "$1" ] && return 0; sleep 0.5; done; return 1; }
# tcp HOST -> "CONNECTED:<server's view of our IP>", "CONNECTED:" if accepted-and-closed locally, "" if refused
tcp(){ udm timeout 3 python3 -c "
import socket
s=socket.create_connection(('$1',443),2); r=''
try:
  s.sendall(b'hi'); r=s.recv(64).decode()
except OSError: pass
print('CONNECTED:'+r)" 2>/dev/null; }
q(){ udm dig +short +time=2 +tries=1 @100.127.125.128 "$1"; }
probe_burst(){ for ip in 13.224.181.11 13.224.181.64 13.224.181.76 13.224.181.82; do tcp $ip >/dev/null & done; sleep 1; q ping.ui.com >/dev/null; }

PIDS=""
cleanup(){ [ -n "$PIDS" ] && kill $PIDS 2>/dev/null; for n in udm gw inet; do ip netns del $n 2>/dev/null; done; }
trap cleanup EXIT
cleanup
for n in udm gw inet; do ip netns add $n; ip -n $n link set lo up; done
ip link add udm0 netns udm type veth peer name gre1 netns gw
ip link add wlan0 netns gw type veth peer name hs0 netns inet
udm ip addr add 100.127.125.129/31 dev udm0; udm ip link set udm0 mtu 1476 up
udm ip route add default via 100.127.125.128
gw ip addr add 172.20.10.2/28 dev wlan0; gw ip link set wlan0 up
inet ip addr add 172.20.10.1/28 dev hs0; inet ip link set hs0 up
SERVERS="13.224.181.11 13.224.181.64 13.224.181.76 13.224.181.82 93.184.216.34 151.101.1.1 104.16.0.1"
for a in 1.1.1.1 $SERVERS; do inet ip addr add $a/32 dev lo; done
inet sysctl -qw net.ipv4.ip_forward=1
# segment in software before the veth, so the length filters below see wire-sized packets
for d in "gw wlan0" "gw gre1" "udm udm0" "inet hs0"; do set -- $d; ip netns exec $1 ethtool -K $2 tso off gso off gro off >/dev/null 2>&1; done
BH='table ip blackhole {
  chain pre { type filter hook prerouting priority -300; policy accept; iifname "IF" ip length > 1400 counter drop; }
}'
inet nft -f - <<<"${BH/IF/hs0}"     # upload direction
gw nft -f - <<<"${BH/IF/wlan0}"     # download direction
inet python3 -c "
import socket,threading
def h(c):
  f=c.makefile('rb');cmd,n=f.readline().split();n=int(n)
  if cmd==b'GET': c.sendall(b'x'*n)
  else:
    got=0
    while got<n:
      d=f.read1(65536)
      if not d: break
      got+=len(d)
    c.sendall(b'OK %d' % got)
  c.close()
s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(('93.184.216.34',8080));s.listen(20)
while True:
  c,_=s.accept();threading.Thread(target=h,args=(c,)).start()" >/dev/null 2>&1 &
PIDS="$PIDS $!"
inet python3 -c "
import socket,threading
def srv(ip):
  s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind((ip,443));s.listen(50)
  while True:
    c,a=s.accept();c.recv(10);c.sendall(a[0].encode());c.close()
for ip in '$SERVERS'.split(): threading.Thread(target=srv,args=(ip,)).start()" >/dev/null 2>&1 &
PIDS="$PIDS $!"
inet python3 -I -c "
import sys,time;sys.path.insert(0,'$(pwd)')
from uhg.dnsprobe import ProbeDNS
d=ProbeDNS('0.0.0.0',53,['com','org','net'],'198.51.100.7');d.start()
while True: time.sleep(3600)" >/dev/null 2>&1 &
PIDS="$PIDS $!"
gw python3 -I tests/e2e_gateway.py > /tmp/uhg-e2e-gw.log 2>&1 &
PIDS="$PIDS $!"
for _ in $(seq 1 40); do gw curl -s -o /dev/null localhost:8088/api/status && break; sleep 0.25; done

echo "== 1. STANDBY: UniFi health checks are answered locally"
[ "$(state)" = STANDBY ] && ok "starts in STANDBY" || bad "state=$(state)"
a=$(q ping.ui.com); [ "$a" = 203.0.113.10 ] && ok "DNS probe to tunnel peer answered ($a)" || bad "DNS probe answer '$a'"
a=$(udm dig +short +time=2 +tries=1 @1.1.1.1 ui.com); [ "$a" = 203.0.113.10 ] && ok "DNS probe to other resolver answered" || bad "answer '$a'"
r=$(tcp 13.224.181.11); [ "$r" = "CONNECTED:" ] && ok "TCP :443 health check accepted locally" || bad "TCP check got '$r'"
udm ping -c2 -W1 -q 9.9.9.9 >/dev/null && ok "ICMP probe answered" || bad "ICMP probe not answered"
udm dig +time=2 +tries=1 @100.127.125.128 example.org | grep -q SERVFAIL && ok "non-probe DNS gets SERVFAIL" || bad "non-probe DNS not SERVFAIL"
[ "$(state)" = STANDBY ] && ok "one stray name/flow does not trigger" || bad "triggered too early: $(state)"

echo "== 2. Periodic UniFi health-check bursts do not trigger, and are learned"
probe_burst; sleep 24; probe_burst; sleep 2
[ "$(state)" = STANDBY ] && ok "health-check bursts did not trigger" || bad "state=$(state)"
status | grep -q '13.224.181.0/24' && ok "learned 13.224.181.0/24 as health-check target" || bad "not learned: $(status | python3 -c 'import sys,json;print(json.load(sys.stdin)["engine"].get("learned_probe_prefixes"))')"

echo "== 3. Failover (diverse destinations + DNS names) -> ACTIVE"
for ip in 93.184.216.34 151.101.1.1 104.16.0.1; do tcp $ip >/dev/null & done
for n in netflix.com github.com apple.com; do q $n >/dev/null & done; sleep 2
wait_state ACTIVE && ok "reached ACTIVE" || bad "state=$(state)"
r=$(tcp 93.184.216.34); [ "$r" = CONNECTED:172.20.10.2 ] && ok "client TCP forwarded + NAT ($r)" || bad "TCP via hotspot '$r'"
a=$(q example.org); [ "$a" = 198.51.100.7 ] && ok "DNS via tunnel peer forwarded to hotspot resolver ($a)" || bad "forwarded DNS '$a'"
a=$(q ping.ui.com); [ "$a" = 198.51.100.7 ] && ok "probe DNS is honest (forwarded) in ACTIVE" || bad "probe DNS '$a'"
udm ping -c2 -W1 -q 1.1.1.1 >/dev/null && ok "real ICMP via hotspot" || bad "ICMP via hotspot failed"
udm ping -c2 -W1 -q 203.0.113.10 >/dev/null && ok "ping to cached synthetic answer is measured via hotspot (-> 1.1.1.1)" || bad "synthetic-answer ping black-holed in ACTIVE"
udm ping -c2 -W1 -q 9.9.9.9 >/dev/null && bad "9.9.9.9 still spoofed in ACTIVE" || ok "ICMP probes honest in ACTIVE"

echo "== 3b. Hotspot path MTU (black hole above 1400 bytes)"
mtu(){ status | python3 -c 'import sys,json;e=json.load(sys.stdin)["engine"];print(e.get("uplink_mtu"),e.get("uplink_mtu_source"))'; }
for _ in $(seq 1 60); do [ "$(mtu)" = "1400 detected" ] && break; sleep 0.5; done
[ "$(mtu)" = "1400 detected" ] && ok "auto-detected path MTU 1400" || bad "uplink MTU: $(mtu)"
bulk(){ udm timeout 8 python3 -c "
import socket,sys
s=socket.create_connection(('93.184.216.34',8080),3);s.settimeout(5);n=300000
if '$1'=='GET':
  s.sendall(b'GET %d\n'%n);got=0
  while got<n:
    d=s.recv(65536)
    if not d: break
    got+=len(d)
  print(got)
else:
  s.sendall(b'PUT %d\n'%n+b'y'*n);print(s.recv(64).decode().split()[1])" 2>/dev/null; }
[ "$(bulk GET)" = 300000 ] && ok "300 kB download through the black-holed path (MSS clamped)" || bad "download stalled"
[ "$(bulk PUT)" = 300000 ] && ok "300 kB upload through the black-holed path" || bad "upload stalled"
udm ping -c1 -W2 -M do -s 1440 1.1.1.1 2>&1 | grep -qiE 'frag needed|mtu = 1400|message too long' \
  && ok "oversized DF packet gets 'fragmentation needed' from the gateway" || bad "no PMTU feedback for DF packets"
gw curl -s -u admin:test -X POST -d '{"uplink_mtu":1300}' localhost:8088/api/settings >/dev/null
[ "$(mtu)" = "1300 manual" ] && gw ip route show table 100 | grep -q 'mtu lock 1300' && ok "manual MTU applied live" || bad "manual MTU: $(mtu)"
gw curl -s -u admin:test -X POST -d '{"uplink_mtu":0}' localhost:8088/api/settings >/dev/null

echo "== 4. Failback: only health checks remain -> DRAINING -> STANDBY"
for i in 1 2 3 4; do probe_burst; sleep 3; done
wait_state STANDBY 60 && ok "returned to STANDBY while health checks continued" || bad "state=$(state)"
r=$(tcp 93.184.216.34); [ "$r" = "CONNECTED:" ] && ok "client TCP answered locally again (not forwarded)" || bad "got '$r'"
a=$(q ping.ui.com); [ "$a" = 203.0.113.10 ] && ok "DNS spoofing restored" || bad "'$a'"
sleep 3; l=$(status | python3 -c 'import sys,json;print(",".join(json.load(sys.stdin)["engine"].get("learned_probe_prefixes") or []))')
[ "$l" = "13.224.181.0/24" ] && ok "client destinations from the outage were NOT learned as probes" || bad "learned after failback: $l"

echo "== 5. Manual test mode via web API"
gw curl -s -u admin:test -X POST -d '{"seconds":60}' localhost:8088/api/test >/dev/null
wait_state ACTIVE && ok "forced ACTIVE via /api/test" || bad "state=$(state)"
gw curl -s -X POST -d '{"seconds":60}' -o /dev/null -w '%{http_code}' localhost:8088/api/test | grep -q 401 && ok "API write without password rejected" || bad "unauthenticated write accepted"

echo
echo "RESULT: $PASS passed, $FAIL failed (gw log: /tmp/uhg-e2e-gw.log)"
[ $FAIL -eq 0 ]
