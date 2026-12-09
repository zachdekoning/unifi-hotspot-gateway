"""Small, dependency-free helpers to read Linux network/system state."""
from __future__ import annotations

import ipaddress
import json
import subprocess
from pathlib import Path


def run_json(args: list[str]):
    out = subprocess.run(args, capture_output=True, text=True, check=False).stdout
    try:
        return json.loads(out) if out.strip() else []
    except json.JSONDecodeError:
        return []


def iface_mac(iface: str) -> str:
    try:
        return Path(f"/sys/class/net/{iface}/address").read_text().strip()
    except OSError:
        return ""


def iface_ipv4(iface: str) -> tuple[str, str] | None:
    """Return (ip, netmask) of the first IPv4 on iface."""
    for link in run_json(["ip", "-j", "-4", "addr", "show", "dev", iface]):
        for a in link.get("addr_info", []):
            if a.get("family") == "inet":
                net = ipaddress.ip_interface(f"{a['local']}/{a['prefixlen']}")
                return a["local"], str(net.netmask)
    return None


def iface_up(iface: str) -> bool:
    try:
        return Path(f"/sys/class/net/{iface}/operstate").read_text().strip() in ("up", "unknown")
    except OSError:
        return False


def iface_mtu(iface: str) -> int | None:
    try:
        return int(Path(f"/sys/class/net/{iface}/mtu").read_text())
    except (OSError, ValueError):
        return None


def iface_counters(iface: str) -> dict[str, int]:
    base = Path(f"/sys/class/net/{iface}/statistics")
    out = {}
    for k in ("rx_bytes", "tx_bytes", "rx_packets", "tx_packets", "rx_errors", "tx_errors", "rx_dropped", "tx_dropped"):
        try:
            out[k] = int((base / k).read_text())
        except (OSError, ValueError):
            out[k] = 0
    return out


def default_gateway(iface: str | None = None, table: str = "main") -> str | None:
    args = ["ip", "-j", "-4", "route", "show", "default", "table", table]
    if iface:
        args += ["dev", iface]
    for r in run_json(args):
        if r.get("gateway"):
            return r["gateway"]
    return None


def uptime() -> int:
    try:
        return int(float(Path("/proc/uptime").read_text().split()[0]))
    except OSError:
        return 0


def loadavg() -> tuple[str, str, str]:
    try:
        a = Path("/proc/loadavg").read_text().split()
        return a[0], a[1], a[2]
    except OSError:
        return "0", "0", "0"


def meminfo() -> tuple[int, int]:
    """(total_bytes, used_bytes)"""
    vals = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            vals[k] = int(v.split()[0]) * 1024
    except OSError:
        return 0, 0
    total = vals.get("MemTotal", 0)
    avail = vals.get("MemAvailable", vals.get("MemFree", 0))
    return total, total - avail


def cpu_percent_sample(prev: list[int] | None) -> tuple[float, list[int]]:
    try:
        f = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
    except OSError:
        return 0.0, prev or []
    if not prev:
        return 0.0, f
    idle = (f[3] + f[4]) - (prev[3] + prev[4])
    total = sum(f) - sum(prev)
    return (100.0 * (total - idle) / total if total > 0 else 0.0), f
