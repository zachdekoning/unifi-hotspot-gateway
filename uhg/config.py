"""Configuration (operator-editable) and persistent state (agent-managed)."""
from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

CONFIG_PATH = Path(os.environ.get("UHG_CONFIG", "/etc/uhg/config.json"))
STATE_PATH = Path(os.environ.get("UHG_STATE", "/var/lib/uhg/state.json"))


@dataclass
class Hotspot:
    ssid: str
    psk: str = ""
    priority: int = 10          # higher = tried first
    enabled: bool = True


@dataclass
class Config:
    # --- identity of the emulated device ---------------------------------
    lan_iface: str = "eth0"            # LAN link to the UDM (GRE underlay)
    wifi_iface: str = "wlan0"          # station interface for the hotspot
    device_mac: str = ""               # default: MAC of lan_iface
    model: str = "UMBBE630"            # U5G Max (sysid e630)
    model_display: str = "U5G Max"
    # Built-in default firmware version to report. firmware.py replaces it with the newest
    # release from Ubiquiti's catalog (checked every firmware_check_hours) or with the version
    # the controller asks to upgrade to, so UniFi doesn't show "Update available".
    firmware_version: str = "8.0.4.19980"
    firmware_auto: bool = True         # false: always report firmware_version, never fetch
    firmware_check_hours: int = 24
    hostname: str = "U5G-Max"
    country: str = "US"
    report_host_netmask: bool = True   # report /32 so UniFi adopts via inform, not SSH (see payload.py)
    inform_url: str = ""               # empty: last working URL, then http://<IPv4 gateway>:8080/inform, then http://unifi:8080/inform

    # --- GRE (filled from controller system_cfg; these are fallbacks) ------
    gre_iface: str = "gre1"
    gre_local_ip: str = "100.127.125.128"
    gre_netmask: str = "255.255.255.254"
    route_table: int = 100             # policy table holding the hotspot default route

    # --- on-demand behaviour ------------------------------------------------
    probe_domains: list = field(default_factory=lambda: ["ui.com", "ping.ui.com", "www.ui.com"])
    probe_answer_ipv4: str = "203.0.113.10"   # what fake DNS answers return in standby
    trigger_prefixes: int = 3          # distinct non-probe destination /24s in the last 15 s ...
    trigger_names: int = 3             # ... or distinct non-probe DNS names within trigger_window_s
    trigger_window_s: float = 10.0
    # Known UniFi health-check target /24s (seen on a UDM Pro, UniFi OS 6.0.19: TCP :443 SYN
    # bursts every ~30 s). More are learned automatically from periodic traffic.
    probe_prefixes: list = field(default_factory=lambda: ["13.224.181"])
    probe_real_target: str = "1.1.1.1"   # ACTIVE: pings to our synthetic DNS answer go here
    # After UniFi fails back, leave the hotspot once there has been no client demand for this
    # long. Short enough not to hold the phone's hotspot for long, long enough to ride out WAN1
    # link flapping (demand returning within the window keeps the hotspot). Editable in the web UI.
    idle_timeout_s: int = 60
    join_timeout_s: int = 30           # per activation attempt
    abort_after_s: int = 120           # give up spoofing health if no hotspot this long
    drain_s: int = 20
    ignore_ports: list = field(default_factory=lambda: [53, 123])   # never count as trigger
    # Path MTU through the hotspot (bytes). 0 = auto: start at 1280 and measure the real value
    # after joining (see datapath.probe_path_mtu); 1280-1500 = fixed. Phones' cellular links are
    # often below the tunnel's 1476, and their networks may drop oversized packets silently.
    uplink_mtu: int = 0

    # --- hotspots & UI --------------------------------------------------------
    hotspots: list = field(default_factory=list)   # list[Hotspot as dict]
    web_listen: str = "0.0.0.0"
    web_port: int = 8088
    # Web UI password as a PBKDF2 hash (see auth.py). Empty => setup mode: the UI asks the
    # first visitor to set one and is open to local-network clients until then.
    web_password_hash: str = ""
    web_password: str = ""             # legacy plain text (config v2); migrated to the hash on load
    web_allowed_hosts: list = field(default_factory=list)   # extra DNS names for the UI (FQDNs)

    config_version: int = 3

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "Config":
        data = json.loads(path.read_text()) if path.exists() else {}
        migrated = False
        if data and data.get("config_version", 1) < 2:
            # v1 shipped idle_timeout_s=300; keep values a user changed, migrate the old default
            if data.get("idle_timeout_s") == 300:
                data["idle_timeout_s"] = 60
            data.pop("trigger_flows", None)
            data["config_version"] = 2
            migrated = True
        if data and data.get("config_version", 1) < 3:
            # v2 stored the installer-generated web password in plain text: hash it
            if data.get("web_password") and not data.get("web_password_hash"):
                from .auth import hash_password
                data["web_password_hash"] = hash_password(data["web_password"])
            data["web_password"] = ""
            data["config_version"] = 3
            migrated = True
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        cfg = cls(**known)
        cfg._migrated = migrated
        return cfg

    @property
    def needs_save(self) -> bool:
        return getattr(self, "_migrated", False)

    @property
    def password_set(self) -> bool:
        return bool(self.web_password_hash or self.web_password)

    def save(self, path: Path = CONFIG_PATH) -> None:
        _atomic_write(path, json.dumps(asdict(self), indent=2), mode=0o600)

    def hotspot_list(self) -> list[Hotspot]:
        return [Hotspot(**h) for h in self.hotspots]


class State:
    """Adoption state persisted across restarts (authkey, cfgversion, pushed configs)."""

    def __init__(self, path: Path = STATE_PATH):
        self.path = path
        self._lock = threading.Lock()
        self.data = json.loads(path.read_text()) if path.exists() else {}

    def get(self, key, default=None):
        with self._lock:
            return self.data.get(key, default)

    def update(self, **kw) -> None:
        with self._lock:
            self.data.update(kw)
            _atomic_write(self.path, json.dumps(self.data, indent=2), mode=0o600)

    def reset_adoption(self) -> None:
        with self._lock:
            for k in ("authkey", "cfgversion", "mgmt_cfg", "system_cfg", "adopted", "use_aes_gcm"):
                self.data.pop(k, None)
            _atomic_write(self.path, json.dumps(self.data, indent=2), mode=0o600)


def _atomic_write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def set_device_mac(cfg: Config, state: State, mac: str, current: str) -> bool:
    """Report `mac` to UniFi instead of `current`. UniFi identifies devices by MAC, so a different
    one is a new device and can't use the old one's adoption. Returns True if the adoption was
    reset. The caller saves cfg afterwards: if that never happens, the next start does it again."""
    mac = mac.strip().lower().replace("-", ":")
    if not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", mac) or mac == "00:00:00:00:00:00":
        raise ValueError(f"not a MAC address: {mac!r}")
    if int(mac[:2], 16) & 1:
        raise ValueError(f"{mac} is a multicast address; the first byte must be even, e.g. 02")
    cfg.device_mac = mac
    if mac == current.lower():
        return False
    state.reset_adoption()
    return True


def parse_kv(text: str) -> dict[str, str]:
    """Parse UniFi key=value config text (mgmt_cfg / system_cfg)."""
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out
