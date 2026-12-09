"""Serves the real web UI with realistic mock data, for documentation screenshots.

    python3 tools/screenshots/demo_server.py [PORT] [STATE]     # STATE: ACTIVE (default) or STANDBY

Nothing here touches the network configuration: the engine, hotspot manager and datapath
are stand-ins. Used by capture.js; also handy for working on ui.html without hardware.
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from uhg.config import Config, Hotspot  # noqa: E402
from uhg.web import WebUI  # noqa: E402

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 18080
STATE = sys.argv[2] if len(sys.argv) > 2 else "ACTIVE"
PHONE = "Alex’s iPhone"
T0 = time.time()


class Agent:
    status = "connected"
    controller_url = "http://192.168.1.1:8080/inform"
    last_error = ""
    mac = "d8:3a:dd:4c:19:07"

    @property
    def last_inform(self):
        return time.time() - 4


class Engine:
    def status(self):
        ev = [
            (-86400 * 2 - 600, "STANDBY", "ACTIVATING", "client demand: 6 new destination networks, 2 DNS names"),
            (-86400 * 2 - 596, "ACTIVATING", "ACTIVE", f"joined '{PHONE}'"),
            (-86400 * 2 + 1500, "ACTIVE", "DRAINING", "no client flows for 60s (UniFi failed back)"),
            (-86400 * 2 + 1520, "DRAINING", "STANDBY", "drained"),
            (-7200, "STANDBY", "ACTIVATING", "manual test for 600s"),
            (-7194, "ACTIVATING", "ACTIVE", f"joined '{PHONE}'"),
            (-6594, "ACTIVE", "DRAINING", "test ended"),
            (-6574, "DRAINING", "STANDBY", "drained"),
        ]
        if STATE == "ACTIVE":
            ev += [(-262, "STANDBY", "ACTIVATING", "client demand: 7 new destination networks, 0 DNS names"),
                   (-259, "ACTIVATING", "ACTIVE", f"joined '{PHONE}'")]
        since = 259 if STATE == "ACTIVE" else 6574
        return {"state": STATE, "since": time.monotonic() - since,
                "reason": f"joined '{PHONE}'" if STATE == "ACTIVE" else "drained",
                "activations": 3 if STATE == "ACTIVE" else 2, "forced": False, "last_ssid": PHONE,
                "learned_probe_prefixes": ["13.224.181.0/24"],
                "uplink_mtu": 1428, "uplink_mtu_source": "detected",
                "events": [{"t": T0 + dt, "from": a, "to": b, "reason": r} for dt, a, b, r in ev]}

    def force_active(self, seconds):
        pass

    def cancel_force(self):
        pass

    def mtu_setting_changed(self):
        pass


class Hotspots:
    def status(self):
        if STATE != "ACTIVE":
            return {"connected": False}
        return {"connected": True, "ssid": PHONE, "signal_dbm": -54, "ip": "172.20.10.3",
                "netmask": "255.255.255.240", "gateway": "172.20.10.1", "band": "2.4GHz"}

    def list(self):
        return cfg.hotspot_list()

    def scan(self):
        time.sleep(0.8)
        return [{"ssid": PHONE, "signal": 82, "security": "WPA2", "freq": "2437 MHz"},
                {"ssid": "Sam’s Pixel", "signal": 64, "security": "WPA2 WPA3", "freq": "2462 MHz"},
                {"ssid": "HomeNet", "signal": 58, "security": "WPA2", "freq": "2412 MHz"},
                {"ssid": "Guest-WiFi", "signal": 31, "security": "", "freq": "2437 MHz"}]


class Datapath:
    gre_ip, peer_ip, remote_ip = "100.127.125.128", "100.127.125.129", "192.168.1.1"

    def counters(self):
        return {"fwd_bytes": 183_400_000 if STATE == "ACTIVE" else 96_200_000}


class DemoUI(WebUI):
    def status(self):
        s = super().status()
        s["host"].update(hostname="hotspot-gw", lan_ip="192.168.1.50", lan_iface="eth0",
                         uptime=86400 * 6 + 3 * 3600, service_uptime=86400 * 2 + 5 * 3600)
        return s


class Firmware:
    def status(self):
        return {"version": "8.0.4.19980", "auto": True, "source": "catalog", "latest_catalog": "8.0.4.19980",
                "checked_at": time.time() - 3 * 3600 - 120, "error": ""}


cfg = Config(lan_iface="lo", wifi_iface="wlan0", web_listen="127.0.0.1", web_port=PORT, hotspots=[
    Hotspot(PHONE, "demo-password", 20).__dict__,
    Hotspot("Sam’s Pixel", "demo-password", 10).__dict__,
    Hotspot("Travel Router", "", 5, False).__dict__,
])
cfg.save = lambda *a, **k: None
DemoUI(cfg, Agent(), Engine(), Hotspots(), Datapath(), lambda: None, firmware=Firmware()).start()
print(f"demo UI ({STATE}) on http://127.0.0.1:{PORT}/", flush=True)
while True:
    time.sleep(3600)
