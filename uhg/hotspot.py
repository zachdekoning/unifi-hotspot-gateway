"""Hotspot (Wi-Fi station) management.

NetworkManagerBackend: each configured hotspot becomes an NM profile `uhg-<n>` with
autoconnect=no and ipv4.never-default=yes, so joining a hotspot never changes the
host's own default route (management stays on the LAN). The datapath installs the
hotspot gateway into the policy table used for GRE traffic.

StaticBackend: test double (veth with a fixed address) used in namespace tests.
"""
from __future__ import annotations

import ipaddress
import logging
import re
import subprocess
import threading
import time

from .config import Config, Hotspot
from . import sysinfo

log = logging.getLogger("uhg.hotspot")


def _nm(*args: str, timeout: int = 40) -> subprocess.CompletedProcess:
    return subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)


def _nm_split(line: str) -> list[str]:
    """Split nmcli -t output (':' separated, '\\:' escaped)."""
    return [p.replace("\\:", ":") for p in re.split(r"(?<!\\):", line)]


def iw_unescape(s: str) -> str:
    """`iw` prints non-ASCII SSID bytes as \\xNN escapes ("Alex\\xe2\\x80\\x99s iPhone")."""
    if "\\x" not in s:
        return s
    raw = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), s)
    try:
        return raw.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return s


def dhcp_option(nmcli_out: str, key: str) -> str:
    """Exact-key lookup in `nmcli -t -f DHCP4.OPTION dev show` output.

    Lines look like `DHCP4.OPTION[25]:routers = 172.20.10.1`. Must be anchored: an iPhone
    hotspot lease also contains `requested_routers = 1`, which an unanchored search for
    "routers = " matched first (found on real hardware: default route via 1.0.0.0).
    """
    m = re.search(rf"(?m)^DHCP4\.OPTION\[\d+\]:{re.escape(key)} = (.+?)\s*$", nmcli_out)
    return m.group(1) if m else ""


class HotspotManager:
    def __init__(self, cfg: Config, backend=None):
        self.cfg = cfg
        self.backend = backend or NetworkManagerBackend(cfg)
        self._lock = threading.Lock()
        self.last_error = ""

    def list(self) -> list[Hotspot]:
        return self.cfg.hotspot_list()

    def configured(self) -> bool:
        return any(h.enabled for h in self.list())

    def sync_profiles(self) -> None:
        with self._lock:
            self.backend.sync(self.list())

    def scan(self) -> list[dict]:
        return self.backend.scan()

    def connect(self) -> bool:
        """Join the highest-priority visible enabled hotspot."""
        with self._lock:
            cands = sorted((h for h in self.list() if h.enabled), key=lambda h: -h.priority)
            if not cands:
                self.last_error = "no hotspots configured"
                return False
            visible = {n["ssid"]: n for n in self.backend.scan()}
            ordered = [h for h in cands if h.ssid in visible] + [h for h in cands if h.ssid not in visible]
            for h in ordered:
                log.info("joining hotspot %r (visible=%s)", h.ssid, h.ssid in visible)
                ok, err = self.backend.up(h, self.cfg.join_timeout_s)
                if not ok and "could not be found" in err:
                    # iOS hotspots often appear only after being probed: rescan and retry once
                    self.backend.scan()
                    ok, err = self.backend.up(h, self.cfg.join_timeout_s)
                if ok:
                    self.last_error = ""
                    return True
                self.last_error = f"{h.ssid}: {err}"
                log.warning("join %r failed: %s", h.ssid, err)
            return False

    def disconnect(self) -> None:
        with self._lock:
            self.backend.down()

    def status(self) -> dict:
        return self.backend.status()


class NetworkManagerBackend:
    PREFIX = "uhg-"

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def _name(self, idx: int) -> str:
        return f"{self.PREFIX}{idx}"

    def sync(self, hotspots: list[Hotspot]) -> None:
        existing = [l.split(":")[0] for l in _nm("-t", "-f", "NAME", "con", "show").stdout.splitlines()]
        wanted = {}
        for i, h in enumerate(hotspots):
            wanted[self._name(i)] = h
        for name in existing:
            if name.startswith(self.PREFIX) and name not in wanted:
                _nm("con", "delete", name)
        for name, h in wanted.items():
            # route-table: NM installs this link's routes (incl. default) only in the policy
            # table used for GRE traffic, never in main -> host management stays on the LAN.
            common = ["connection.autoconnect", "no", "ipv4.method", "auto",
                      "ipv4.route-table", str(self.cfg.route_table), "ipv4.route-metric", "50",
                      "ipv4.ignore-auto-dns", "yes", "ipv6.method", "disabled",
                      "802-11-wireless.ssid", h.ssid, "connection.interface-name", self.cfg.wifi_iface,
                      # directed probe requests: wakes iPhone/iPad hotspots that are not beaconing
                      "802-11-wireless.hidden", "yes"]
            sec = (["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", h.psk] if h.psk
                   else ["remove", "wifi-sec"])
            if name in existing:
                p = _nm("con", "modify", name, *common)
                if h.psk:
                    _nm("con", "modify", name, *sec)
            else:
                p = _nm("con", "add", "type", "wifi", "con-name", name, "ifname", self.cfg.wifi_iface,
                        "ssid", h.ssid, *common, *(sec if h.psk else []))
            if p.returncode:
                log.error("nmcli profile %s: %s", name, p.stderr.strip())

    def scan(self) -> list[dict]:
        _nm("dev", "wifi", "rescan", "ifname", self.cfg.wifi_iface, timeout=15)
        time.sleep(2)
        out = _nm("-t", "-f", "SSID,SIGNAL,SECURITY,FREQ", "dev", "wifi", "list",
                  "ifname", self.cfg.wifi_iface, "--rescan", "no").stdout
        nets = {}
        for line in out.splitlines():
            parts = _nm_split(line)
            if len(parts) < 4 or not parts[0]:
                continue
            sig = int(parts[1] or 0)
            if parts[0] not in nets or nets[parts[0]]["signal"] < sig:
                nets[parts[0]] = {"ssid": parts[0], "signal": sig, "security": parts[2], "freq": parts[3]}
        return sorted(nets.values(), key=lambda n: -n["signal"])

    def up(self, h: Hotspot, timeout: int) -> tuple[bool, str]:
        idx = next((i for i, x in enumerate(self.cfg.hotspot_list()) if x.ssid == h.ssid), None)
        if idx is None:
            return False, "unknown hotspot"
        p = _nm("--wait", str(timeout), "con", "up", self._name(idx), timeout=timeout + 10)
        return p.returncode == 0, (p.stderr or p.stdout).strip()

    def down(self) -> None:
        _nm("dev", "disconnect", self.cfg.wifi_iface)

    def status(self) -> dict:
        iface = self.cfg.wifi_iface
        out = _nm("-t", "-f", "GENERAL.STATE,GENERAL.CONNECTION,IP4.ADDRESS,IP4.GATEWAY", "dev", "show", iface).stdout
        vals = {}
        for line in out.splitlines():
            k, _, v = line.partition(":")
            vals.setdefault(k.split("[")[0], v)
        conn = vals.get("GENERAL.CONNECTION", "")
        connected = vals.get("GENERAL.STATE", "").startswith("100") and conn.startswith(self.PREFIX)
        st = {"connected": connected, "profile": conn}
        if connected:
            addr = vals.get("IP4.ADDRESS", "")
            if "/" in addr:
                itf = ipaddress.ip_interface(addr)
                st["ip"], st["netmask"] = str(itf.ip), str(itf.netmask)
            opts = _nm("-t", "-f", "DHCP4.OPTION", "dev", "show", iface).stdout
            gw = (vals.get("IP4.GATEWAY") or "").replace("\\:", ":")
            if not gw or gw == "--":
                gw = (dhcp_option(opts, "routers").split() or [""])[0]
            try:                                   # comes from the hotspot's DHCP server
                gw = str(ipaddress.IPv4Address(gw))
            except ValueError:
                gw = ""
            st["gateway"] = gw or None
            # profiles use ignore-auto-dns (keep the host's own resolv.conf), so read the
            # hotspot's resolvers from the DHCP lease for active-mode DNS forwarding
            dns = dhcp_option(opts, "domain_name_servers").split()
            st["dns"] = dns or ([gw] if gw else [])
            link = subprocess.run(["iw", "dev", iface, "link"], capture_output=True, text=True).stdout
            m = re.search(r"SSID: (.+)", link)
            st["ssid"] = iw_unescape(m.group(1).strip()) if m else ""
            m = re.search(r"signal: (-?\d+)", link)
            st["signal_dbm"] = int(m.group(1)) if m else None
            m = re.search(r"freq: (\d+)", link)
            st["band"] = ("5GHz" if m and int(m.group(1)) > 4000 else "2.4GHz") if m else ""
        elif conn and not conn.startswith(self.PREFIX) and conn != "--":
            st["foreign_connection"] = conn     # wlan0 is used by something else!
        return st


class StaticBackend:
    """Test backend: pretends a hotspot is reachable at a fixed IP/gateway."""

    def __init__(self, cfg: Config, ip: str, gateway: str, ssid: str = "TestHotspot"):
        self.cfg, self.ip, self.gateway, self.ssid = cfg, ip, gateway, ssid
        self.connected = False
        self.ups = 0

    def sync(self, hotspots):
        pass

    def scan(self):
        return [{"ssid": self.ssid, "signal": 70, "security": "WPA2", "freq": "2437"}]

    def up(self, h, timeout):
        self.connected, self.ups = True, self.ups + 1
        return True, ""

    def down(self):
        self.connected = False

    def status(self):
        if not self.connected:
            return {"connected": False}
        return {"connected": True, "ssid": self.ssid, "ip": self.ip, "netmask": "255.255.255.0",
                "gateway": self.gateway, "dns": [self.gateway], "signal_dbm": -55, "band": "2.4GHz"}
