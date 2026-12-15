"""Kernel datapath: GRE termination, policy routing, nftables per state.

    UDM  gre1 100.127.125.129 ──GRE over LAN──▶ host gre1 100.127.125.128 ──NAT──▶ wlan0 ──▶ phone hotspot

Policy routing:
    pref 1000  iif gre1           lookup <route_table>   (default via hotspot, only when ACTIVE)
    pref 1001  iif gre1           unreachable            (never leak GRE traffic to the LAN)
    pref 1002  from <wlan ip>     lookup <route_table>   (the host's own checks through the hotspot)

nftables table `inet uhg` is replaced atomically on every state change.

MTU: UniFi gives gre1 a fixed MTU of 1476 (1500 - 20 outer IPv4 - 4 GRE) on its end, and so do we.
The narrowest link is usually not the tunnel but the phone's cellular uplink behind wlan0, which
this host cannot see. So the hotspot default route carries a locked `uplink_mtu` (configured, or
measured with probe_path_mtu) and TCP SYNs in both directions are clamped to fit it:
  * TCP: both ends agree on segments that fit, nothing has to be fragmented or discovered;
  * other traffic with DF set: this host answers ICMP "fragmentation needed" itself, so path MTU
    discovery works even when the cellular network drops those messages (a "PMTU black hole").
"""
from __future__ import annotations

import ipaddress
import logging
import shlex
import subprocess
import threading
from pathlib import Path

from . import sysinfo

def ipv4_or_none(v) -> str | None:
    """Values from outside (controller config, hotspot DHCP) are interpolated into `ip`
    commands that are shlex-split: accept only a plain dotted-quad IPv4 address."""
    try:
        return str(ipaddress.IPv4Address(str(v).strip()))
    except (ipaddress.AddressValueError, ValueError):
        return None


log = logging.getLogger("uhg.datapath")

DNS_PORT = 5399
TCP_ACCEPT_PORT = 9443     # standby: accepts UniFi TCP health-check connects
RECENT_S = 15              # window of the recent_dst dynamic set
RULE_PREFS = (1000, 1001, 1002)

GRE_MTU = 1476             # what UniFi configures on its end of the tunnel
MIN_MTU = 1280             # IPv6 minimum link MTU: safe on any path; floor for settings and probing
MAX_MTU = 1500
SAFE_MTU = MIN_MTU         # used until auto-detection has a result, or when it cannot measure


class Runner:
    """Executes commands; `prefix` allows running inside a netns for tests, `dry` just logs."""

    def __init__(self, prefix: list[str] | None = None, dry: bool = False):
        self.prefix = prefix or []
        self.dry = dry
        self.history: list[str] = []

    def __call__(self, cmd: str, check: bool = False, stdin: str | None = None) -> subprocess.CompletedProcess:
        args = self.prefix + shlex.split(cmd)
        self.history.append(cmd)
        if self.dry:
            log.info("DRY: %s", cmd)
            return subprocess.CompletedProcess(args, 0, "", "")
        try:
            p = subprocess.run(args, input=stdin, capture_output=True, text=True)
        except FileNotFoundError as e:
            if check:
                raise RuntimeError(f"{cmd}: {e}") from e
            log.debug("%s -> %s", cmd, e)
            return subprocess.CompletedProcess(args, 127, "", str(e))
        if p.returncode and check:
            raise RuntimeError(f"{cmd}: {p.stderr.strip()}")
        if p.returncode:
            log.debug("%s -> %s", cmd, p.stderr.strip())
        return p


class Datapath:
    def __init__(self, cfg, run: Runner | None = None, gre_kind: str = "gre"):
        self.cfg = cfg
        self.run = run or Runner()
        self.gre_kind = gre_kind      # tests use an existing veth named gre1 ("existing")
        self.gre_ip = cfg.gre_local_ip
        self.gre_mask = cfg.gre_netmask
        self.remote_ip = None         # UDM LAN IP (GRE peer)
        self.local_ip = None          # our LAN IP
        self.mode = None
        self._addr = None
        self.uplink_mtu = SAFE_MTU    # path MTU through the hotspot (locked on its default route)
        self._uplink = (None, None)   # (wlan ip, wlan gateway) currently routed
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- addresses
    @property
    def prefixlen(self) -> int:
        return ipaddress.ip_network(f"0.0.0.0/{self.gre_mask}").prefixlen

    @property
    def peer_ip(self) -> str:
        """The UDM's inner address: U5G firmware assumes tunnel IP + 1."""
        return str(ipaddress.ip_address(self.gre_ip) + 1)

    def set_tunnel_params(self, ip: str | None, mask: str | None) -> None:
        if ip:
            good = ipv4_or_none(str(ip).split("/")[0])
            if good:
                self.gre_ip = good
            else:
                log.warning("ignoring invalid tunnel ip from controller: %r", ip)
        if mask:
            try:
                ipaddress.ip_network(f"0.0.0.0/{mask}")
                self.gre_mask = str(mask)
            except ValueError:
                log.warning("ignoring invalid tunnel netmask from controller: %r", mask)

    # --------------------------------------------------------------------- GRE
    def ensure_gre(self, force: bool = False) -> bool:
        """Idempotent: (re)builds gre1 only when endpoints/addressing change or it vanished.

        Called from the controller-config handler AND a 30 s maintenance thread, so it is
        serialized; an earlier version raced and recreated gre1 twice (losing routes).
        """
        with self._lock:
            cfg, r = self.cfg, self.run
            want_addr = (self.gre_ip, self.prefixlen)
            if self.gre_kind == "existing":
                exists, endpoints = True, ("test", "test")
            else:
                lan = sysinfo.iface_ipv4(cfg.lan_iface)
                gw = sysinfo.default_gateway(cfg.lan_iface)
                if not lan or not gw:
                    log.warning("no LAN address/gateway on %s yet; GRE not configured", cfg.lan_iface)
                    return False
                exists = Path(f"/sys/class/net/{cfg.gre_iface}").exists()
                endpoints = (lan[0], gw)
                if force or not exists or endpoints != (self.local_ip, self.remote_ip):
                    r(f"ip link del {cfg.gre_iface}")
                    r(f"ip tunnel add {cfg.gre_iface} mode gre remote {gw} local {lan[0]} ttl 255", check=True)
                    log.info("GRE %s: local %s remote %s", cfg.gre_iface, lan[0], gw)
                    exists, self._addr = False, None
                self.local_ip, self.remote_ip = endpoints
            if not exists or self._addr != want_addr or not sysinfo.iface_up(cfg.gre_iface):
                r(f"ip addr flush dev {cfg.gre_iface}")
                r(f"ip addr add {self.gre_ip}/{self.prefixlen} dev {cfg.gre_iface}", check=True)
                r(f"ip link set {cfg.gre_iface} mtu {GRE_MTU} up", check=True)
                for k, v in (("net.ipv4.ip_forward", "1"),
                             (f"net.ipv4.conf.{cfg.gre_iface}.rp_filter", "2"),
                             (f"net.ipv4.conf.{cfg.wifi_iface}.rp_filter", "2")):
                    r(f"sysctl -qw {k}={v}")
                self._addr = want_addr
            self._rules()
            self._pass_host_firewall()
            r(f"ip route replace {self.peer_ip}/32 dev {cfg.gre_iface} table {cfg.route_table}")
            return True

    @property
    def _firewall_exceptions(self) -> tuple:
        g = self.cfg.gre_iface
        return (f"ts-input -i {g}", f"DOCKER-USER -i {g}", f"DOCKER-USER -o {g}")

    def _pass_host_firewall(self) -> None:
        """Let tunnel traffic past the firewall rules of other software on this host. An accept in
        our own nftables table can't do that: a drop in any table wins. Our table still filters
        everything on gre1 itself, so these exceptions open nothing up.

        Tailscale: `ts-input` drops 100.64.0.0/10, which contains UniFi's tunnel addresses, from
        all interfaces but its own: UniFi's health checks would never reach us.
        Docker: sets the FORWARD policy to drop; `DOCKER-USER` is its hook for exceptions.

        Both rebuild their chains when they restart, hence the re-check with every ensure_gre.
        Where a chain (or iptables) doesn't exist the commands fail and change nothing.
        """
        for spec in self._firewall_exceptions:
            if self.run(f"iptables -w 5 -C {spec} -j ACCEPT").returncode:
                self.run(f"iptables -w 5 -I {spec} -j ACCEPT")

    def _rules(self) -> None:
        """Ensure prefs 1000/1001 exist exactly once (1002 is owned by set_uplink)."""
        cfg, r = self.cfg, self.run
        want = {1000: f"iif {cfg.gre_iface} lookup {cfg.route_table}",
                1001: f"iif {cfg.gre_iface} unreachable"}
        for pref, spec in want.items():
            cur = r(f"ip rule show pref {pref}").stdout.strip()
            if cur and cur.count("\n") == 0 and spec.split()[1] in cur:
                continue
            while r(f"ip rule del pref {pref}").returncode == 0 and r(f"ip rule show pref {pref}").stdout.strip():
                pass
            r(f"ip rule add pref {pref} {spec}")

    # --------------------------------------------------------- hotspot routing
    def set_uplink(self, wlan_ip: str | None, wlan_gw: str | None) -> None:
        # NetworkManager also puts the hotspot's connected/default routes in this table
        # (ipv4.route-table); we only own the default route and the tunnel peer route.
        cfg, r = self.cfg, self.run
        wlan_ip, wlan_gw = ipv4_or_none(wlan_ip), ipv4_or_none(wlan_gw)   # from the hotspot's DHCP
        r(f"ip route del default table {cfg.route_table}")
        r(f"ip rule del pref 1002")
        self._uplink = (wlan_ip, wlan_gw) if wlan_ip and wlan_gw else (None, None)
        if wlan_ip and wlan_gw:
            self._default_route(check=True)
            r(f"ip rule add pref 1002 from {wlan_ip} lookup {cfg.route_table}")
        r(f"ip route replace {self.peer_ip}/32 dev {cfg.gre_iface} table {cfg.route_table}")
        r("ip route flush cache")

    def _default_route(self, check: bool = False) -> None:
        # `mtu lock`: the kernel never raises this from PMTU messages, and forwarding a DF packet
        # larger than it makes this host send "fragmentation needed" back through the tunnel.
        cfg = self.cfg
        self.run(f"ip route replace default via {self._uplink[1]} dev {cfg.wifi_iface} onlink "
                 f"table {cfg.route_table} mtu lock {self.uplink_mtu}", check=check)

    @property
    def mss(self) -> int:
        """TCP MSS that fits both the tunnel and the hotspot path (20 B IPv4 + 20 B TCP)."""
        return min(self.uplink_mtu, GRE_MTU) - 40

    def set_uplink_mtu(self, mtu: int) -> None:
        """Change the hotspot path MTU live: default route + MSS clamp."""
        mtu = max(MIN_MTU, min(MAX_MTU, int(mtu)))
        with self._lock:
            if mtu == self.uplink_mtu:
                return
            self.uplink_mtu = mtu
            if self._uplink[1]:
                self._default_route()
                self.run("ip route flush cache")
            if self.mode:
                self.apply(self.mode)
        log.info("hotspot path MTU %d (TCP MSS %d)", mtu, self.mss)

    def probe_path_mtu(self, target: str, lo: int = MIN_MTU, hi: int = MAX_MTU, tries: int = 2) -> int | None:
        """Measure the IPv4 path MTU through the hotspot with don't-fragment pings to `target`.

        Like `tracepath`, but a lost probe counts as "too big" too: a cellular network that
        silently drops oversized packets (no ICMP back) is exactly the case being detected.
        Returns None when even `lo` does not get through (no ICMP to target, link down):
        nothing can be concluded then.

        The probe needs a route without the MTU lock, or the kernel refuses large probes
        locally; a temporary host route for `target` provides it.
        """
        cfg, (src, gw) = self.cfg, self._uplink
        target = ipv4_or_none(target)
        if not (src and gw and target):
            return None
        hi = min(hi, sysinfo.iface_mtu(cfg.wifi_iface) or hi)
        host_route = f"{target}/32 via {gw} dev {cfg.wifi_iface} onlink table {cfg.route_table}"
        self.run(f"ip route replace {host_route}")
        self.run(f"ip route flush cache")

        def fits(mtu: int) -> bool:
            # payload = MTU - 20 (IPv4) - 8 (ICMP)
            return any(self.run(f"ping -n -q -M do -c 1 -W 1 -I {src} -s {mtu - 28} {target}").returncode == 0
                       for _ in range(tries))
        try:
            if not fits(lo):
                return None
            if fits(hi):
                return hi
            while hi - lo > 1:                     # invariant: lo fits, hi does not
                mid = (lo + hi) // 2
                lo, hi = (mid, hi) if fits(mid) else (lo, mid)
            return lo
        finally:
            self.run(f"ip route del {host_route}")
            self.run("ip route flush cache")

    # --------------------------------------------------------------- nftables
    def ruleset(self, mode: str) -> str:
        """mode: 'standby' (spoof probes, no forwarding) or 'active' (forward + NAT)."""
        c = self.cfg
        g, w, me = c.gre_iface, c.wifi_iface, self.gre_ip
        ignore = ", ".join(str(p) for p in sorted(set(c.ignore_ports)))
        # The UDM uses the tunnel peer (us) as this WAN's DNS server — like the real U5G,
        # which runs dnsmasq on gre1. Always handle it locally (answer or forward).
        fake, real = c.probe_answer_ipv4, c.probe_real_target
        spoof = f"""
    iifname "{g}" ip daddr {me} udp dport 53 dnat ip to {me}:{DNS_PORT}
    iifname "{g}" ip daddr {me} tcp dport 53 dnat ip to {me}:{DNS_PORT}"""
        if mode == "active":
            # The UDM may still ping the synthetic address we answered for ping.ui.com
            # (cached); measure the real hotspot path instead of black-holing it.
            spoof += f"""
    iifname "{g}" ip daddr {fake} icmp type echo-request dnat ip to {real}"""
        if mode == "standby":
            # Observed UniFi health checks on this WAN type: TCP connects to :443 and DNS.
            # Answer them locally so the WAN stays "ready" while the radio is idle.
            spoof += f"""
    iifname "{g}" ip daddr != {me} icmp type echo-request dnat ip to {me}
    iifname "{g}" ip daddr != {me} udp dport 53 dnat ip to {me}:{DNS_PORT}
    iifname "{g}" ip daddr != {me} tcp dport 53 dnat ip to {me}:{DNS_PORT}
    iifname "{g}" ip daddr != {me} tcp dport {{ 80, 443 }} dnat ip to {me}:{TCP_ACCEPT_PORT}"""
        return f"""table inet uhg {{
  counter trigger {{ }}
  counter probes {{ }}
  counter fwd_bytes {{ }}
  set recent_dst {{
    type ipv4_addr; flags dynamic, timeout; timeout {RECENT_S}s; size 4096;
  }}

  chain prerouting_count {{
    type filter hook prerouting priority -150; policy accept;
    iifname "{g}" ip daddr != {me} ct state new tcp dport != {{ {ignore} }} counter name "trigger"
    iifname "{g}" ip daddr != {me} ct state new udp dport != {{ {ignore} }} counter name "trigger"
    iifname "{g}" ip daddr != {me} ct state new meta l4proto {{ tcp, udp }} th dport != {{ {ignore} }} add @recent_dst {{ ip daddr }}
    iifname "{g}" ct state new udp dport 53 counter name "probes"
  }}

  chain prerouting_nat {{
    type nat hook prerouting priority dstnat; policy accept;{spoof}
  }}

  chain input {{
    type filter hook input priority filter; policy accept;
    iifname "{w}" ct state established,related accept
    iifname "{w}" drop
    iifname "{g}" icmp type echo-request accept
    iifname "{g}" udp dport {DNS_PORT} accept
    iifname "{g}" tcp dport {DNS_PORT} accept
    iifname "{g}" tcp dport {TCP_ACCEPT_PORT} accept
    iifname != "{g}" tcp dport {{ {DNS_PORT}, {TCP_ACCEPT_PORT} }} drop
    iifname != "{g}" udp dport {DNS_PORT} drop
    iifname "{g}" ct state established,related accept
    iifname "{g}" drop
  }}

  chain forward {{
    type filter hook forward priority filter; policy accept;
    oifname {{ "{g}", "{w}" }} tcp flags syn tcp option maxseg size > {self.mss} tcp option maxseg size set {self.mss}
    iifname "{g}" oifname "{w}" counter name "fwd_bytes" accept
    iifname "{g}" reject with icmpx type host-unreachable
    iifname "{w}" oifname "{g}" ct state established,related accept
    iifname "{w}" drop
    oifname "{g}" drop
  }}

  chain postrouting_nat {{
    type nat hook postrouting priority srcnat; policy accept;
    oifname "{w}" masquerade
  }}
}}
"""

    def apply(self, mode: str) -> None:
        text = "table inet uhg\ndelete table inet uhg\n" + self.ruleset(mode)
        p = self.run("nft -f -", stdin=text)
        if p.returncode:
            raise RuntimeError(f"nft failed: {p.stderr}")
        if mode != self.mode:
            # flush conntrack for GRE flows so DNAT/forward decisions are re-evaluated
            self.run(f"conntrack -D -s {self.peer_ip}")
        self.mode = mode
        log.info("datapath mode -> %s", mode)

    def counters(self) -> dict[str, int]:
        out = {}
        for name in ("trigger", "probes", "fwd_bytes"):
            p = self.run(f"nft -j list counter inet uhg {name}")
            try:
                import json
                for item in json.loads(p.stdout).get("nftables", []):
                    if "counter" in item:
                        out[name] = item["counter"].get("packets", 0)
                        if name == "fwd_bytes":
                            out[name] = item["counter"].get("bytes", 0)
            except Exception:
                out[name] = 0
        return out

    def recent_destinations(self) -> set[str]:
        """Distinct destinations of new non-ignored flows from the UDM in the last RECENT_S s."""
        import json
        p = self.run("nft -j list set inet uhg recent_dst")
        out = set()
        try:
            for item in json.loads(p.stdout).get("nftables", []):
                for e in item.get("set", {}).get("elem", []) or []:
                    v = e.get("elem", {}).get("val") if isinstance(e, dict) else e
                    if isinstance(v, str):
                        out.add(v)
        except Exception:
            pass
        return out

    def teardown(self) -> None:
        r = self.run
        r("nft delete table inet uhg")
        for spec in self._firewall_exceptions:
            r(f"iptables -w 5 -D {spec} -j ACCEPT")
        for pref in RULE_PREFS:
            r(f"ip rule del pref {pref}")
        r(f"ip route flush table {self.cfg.route_table}")
        if self.gre_kind != "existing":
            r(f"ip link del {self.cfg.gre_iface}")
