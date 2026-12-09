"""Serves the real web UI with hostile values in every server-supplied field (see run.sh)."""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from uhg.config import Config, Hotspot
from uhg.web import WebUI
X = ['<img src=x onerror="window.PWNED=1;alert(1)">', '"><svg onload=alert(2)>', "'); alert(3);//", '${alert(4)}', '<script>alert(5)</script>']
class Agent: status, controller_url, last_inform, mac = X[0], X[1], time.time(), X[2]; last_error = X[3]
class Eng:
    def status(self):
        return {"state": X[4], "since": time.monotonic()-5, "reason": X[0], "activations": X[1], "forced": False,
                "learned_probe_prefixes": [X[2]],
                "events": [{"t": time.time(), "from": X[0], "to": X[1], "reason": X[4]}]}
    def force_active(self, s): pass
    def cancel_force(self): pass
class Hs:
    def status(self): return {"connected": True, "ssid": X[0], "signal_dbm": X[1], "ip": X[2], "gateway": X[3], "foreign_connection": X[4]}
    def list(self): return cfg.hotspot_list()
    def scan(self): return [{"ssid": x, "signal": x, "security": x, "freq": x} for x in X + ["<b onmouseover=alert(9)>new</b>"]]
class Dp:
    gre_ip, peer_ip, remote_ip = X[0], X[1], X[2]
    def counters(self): return {"fwd_bytes": 5}
class Fw:
    def status(self): return {"version": X[0], "auto": True, "source": X[1], "latest_catalog": X[2], "checked_at": time.time() - 60, "error": X[3]}
cfg = Config(lan_iface="lo", wifi_iface=X[3], web_listen="127.0.0.1", web_port=int(sys.argv[1]) if len(sys.argv) > 1 else 18103,
             hotspots=[Hotspot(x, "", 10).__dict__ for x in X])
cfg.save = lambda *a, **k: None
WebUI(cfg, Agent(), Eng(), Hs(), Dp(), lambda: None, firmware=Fw()).start()
while True: time.sleep(60)
