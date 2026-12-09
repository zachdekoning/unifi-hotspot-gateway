"""Builds the inform JSON a U5G (UMBB) device would send.

The `mbb` block is what UniFi Network expects from a mobile-broadband device (U5G/LTE):
  mbb        mode, imei, state, radio, sim[], ip_settings, primary_slot, has_coverage
  mbb.radio  rat, band, networkoperator, mcc_cc2, signal, signal_percent, rsrp, ...
  mbb.sim[]  slot, card_present, active, iccid, mcc, mnc, spn, rxbytes, txbytes
  mbb.state  one of modem_init, updating, sim_activation, searching, connecting, ready, data_limit
See docs/architecture.md#4-what-the-gateway-reports.
"""
from __future__ import annotations

import hashlib
import socket

from . import sysinfo
from .config import Config


def pseudo_iccid(ssid: str) -> str:
    """Stable 19-digit ICCID-looking id per hotspot (89 = telecom prefix)."""
    h = int(hashlib.sha256(ssid.encode()).hexdigest(), 16)
    return "89" + str(h)[:17]


def rssi_percent(rssi: int | None) -> int:
    if rssi is None:
        return 0
    return max(0, min(100, 2 * (rssi + 100)))


class PayloadBuilder:
    def __init__(self, cfg: Config, engine, hotspots, firmware=None):
        self.cfg = cfg
        self.firmware = firmware          # FirmwareTracker: version UniFi considers newest
        self.engine = engine
        self.hotspots = hotspots
        self._cpu_prev = None

    def __call__(self) -> dict:
        cfg = self.cfg
        mac = cfg.device_mac or sysinfo.iface_mac(cfg.lan_iface)
        ip, mask = sysinfo.iface_ipv4(cfg.lan_iface) or ("0.0.0.0", "0.0.0.0")
        total, used = sysinfo.meminfo()
        cpu, self._cpu_prev = sysinfo.cpu_percent_sample(self._cpu_prev)
        l1, l5, l15 = sysinfo.loadavg()
        lan = sysinfo.iface_counters(cfg.lan_iface)
        up = sysinfo.uptime()
        return {
            "model": cfg.model,
            "model_display": cfg.model_display,
            "version": self.firmware.version() if self.firmware else cfg.firmware_version,
            "board_rev": 1,
            "serial": mac.replace(":", "").upper(),
            "hostname": cfg.hostname or socket.gethostname(),
            "ip": ip,
            # /32 on purpose: the controller adopts a device over SSH (ubnt/ubnt + set-inform)
            # when the inform arrives from the reported IP AND the reported subnet contains the
            # controller. We have no such SSH login, so that path stalls adoption (seen on a
            # UDM Pro: "Connection Interrupted", 404 forever, "Invalid user ubnt" in sshd log).
            # A /32 makes the subnet test fail -> "discovered via L3 inform, skip SSH adoption"
            # -> authkey delivered in the next inform reply. The GRE peer only uses "ip".
            "netmask": "255.255.255.255" if cfg.report_host_netmask else mask,
            "gateway_ip": sysinfo.default_gateway(cfg.lan_iface) or "",
            "state": 1,
            "uptime": up,
            "isolated": False,
            "locating": False,
            "if_table": [{
                "name": "br0", "mac": mac, "ip": ip, "netmask": mask, "up": True,
                "rx_bytes": lan["rx_bytes"], "tx_bytes": lan["tx_bytes"],
                "rx_packets": lan["rx_packets"], "tx_packets": lan["tx_packets"],
            }],
            "port_table": [{
                "port_idx": 1, "name": "Port 1", "media": "GE", "up": sysinfo.iface_up(cfg.lan_iface),
                "speed": 1000, "full_duplex": True, "is_uplink": True, "enable": True,
                "rx_bytes": lan["rx_bytes"], "tx_bytes": lan["tx_bytes"],
            }],
            "sys_stats": {"loadavg_1": l1, "loadavg_5": l5, "loadavg_15": l15,
                          "mem_total": total, "mem_used": used},
            "system-stats": {"cpu": f"{cpu:.1f}", "mem": f"{100.0 * used / total:.1f}" if total else "0",
                             "uptime": str(up)},
            "mbb": self.mbb_block(),
        }

    def mbb_block(self) -> dict:
        hs = self.hotspots.status()          # dict from hotspot manager
        eng = self.engine.status()           # dict from failover engine
        ssid = hs.get("ssid") or eng.get("last_ssid") or ""
        connected = hs.get("connected", False)
        # Report "ready" while we can serve as backup (standby with at least one hotspot
        # configured, or actively connected); "searching" while joining; "connecting" on errors.
        st = eng.get("state", "STANDBY")
        if st == "ACTIVATING":
            mstate = "searching"
        elif st == "FAILED":
            mstate = "connecting"
        elif self.hotspots.configured():
            mstate = "ready"
        else:
            mstate = "sim_activation"
        rssi = hs.get("signal_dbm")
        wifi = sysinfo.iface_counters(self.cfg.wifi_iface)
        sims = []
        for i, h in enumerate(self.hotspots.list(), start=1):
            active = connected and h.ssid == ssid
            sims.append({
                "slot": i, "card_present": h.enabled, "active": active,
                "iccid": pseudo_iccid(h.ssid), "mcc": 0, "mnc": 0, "spn": h.ssid,
                "rxbytes": wifi["rx_bytes"] if active else 0,
                "txbytes": wifi["tx_bytes"] if active else 0,
            })
        block = {
            "mode": "failover",
            "state": mstate,
            "imei": "35" + (self.cfg.device_mac or sysinfo.iface_mac(self.cfg.lan_iface)).replace(":", "")[-12:].rjust(13, "0"),
            "primary_slot": 1,
            "has_coverage": connected or mstate == "ready",
            # NOTE: rat, band, networkoperator and mcc_cc2 are mandatory strings for the
            # controller's parser (NullPointerException "mccCc2" otherwise, which silently
            # stalls provisioning).
            "radio": {
                "rat": "LTE" if connected else "",
                "band": hs.get("band", "") or "",
                "mcc_cc2": self.cfg.country,
                "networkoperator": f"Wi-Fi: {ssid}" if ssid else "Wi-Fi hotspot (standby)",
                "signal": rssi if rssi is not None else 0,
                "signal_percent": rssi_percent(rssi) if connected else 0,
                "rsrp": (rssi - 30) if (connected and rssi is not None) else None,
                "mcc": 0, "mnc": 0,
            },
            "sim": sims,
        }
        if hs.get("ip"):
            block["ip_settings"] = {"ipv4_address": hs["ip"], "ipv4_netmask": hs.get("netmask", "255.255.255.0"),
                                    "mtu": eng.get("uplink_mtu", 1500)}
        block["radio"] = {k: v for k, v in block["radio"].items() if v is not None}
        return sanitize_mbb(block)


# Fields the controller dereferences unconditionally. A missing one throws inside the
# site-wide config builder, which stalls provisioning for EVERY device in the site
# (observed on UniFi Network 10.6.x: NullPointerException "mccCc2"). Never send them null.
REQUIRED_RADIO_STR = ("rat", "band", "networkoperator", "mcc_cc2")


def sanitize_mbb(block: dict) -> dict:
    block["state"] = block.get("state") or "modem_init"
    radio = block.setdefault("radio", {})
    for k in REQUIRED_RADIO_STR:
        if not isinstance(radio.get(k), str):
            radio[k] = "" if k != "mcc_cc2" else "US"
    return block
