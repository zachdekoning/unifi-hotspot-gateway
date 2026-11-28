"""Runs the real Engine/Datapath/ProbeDNS/WebUI inside the 'gw' netns (see netns_e2e.sh).

The GRE device is simulated by a veth named gre1, the hotspot by a veth named wlan0
(StaticBackend), so everything except the GRE encapsulation and Wi-Fi association is real.
"""
import logging
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from uhg.config import Config, Hotspot  # noqa: E402
from uhg.datapath import DNS_PORT, TCP_ACCEPT_PORT, Datapath  # noqa: E402
from uhg.dnsprobe import ProbeDNS, TcpAcceptor  # noqa: E402
from uhg.engine import Engine  # noqa: E402
from uhg.hotspot import HotspotManager, StaticBackend  # noqa: E402
from uhg.web import WebUI  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")


class StubAgent:
    status, controller_url, last_inform, last_error, mac = "connected", "test", time.time(), "", "00:00:00:00:00:00"


cfg = Config(lan_iface="lo", wifi_iface="wlan0", hotspots=[Hotspot("TestHotspot", "password1").__dict__],
             trigger_prefixes=3, trigger_names=3, trigger_window_s=10, idle_timeout_s=6, drain_s=2, web_port=8088,
             web_password="test")
dp = Datapath(cfg, gre_kind="existing")
dp.ensure_gre()
dp.set_uplink(None, None)
hs = HotspotManager(cfg, StaticBackend(cfg, ip="172.20.10.2", gateway="172.20.10.1"))
dns = ProbeDNS("0.0.0.0", DNS_PORT, cfg.probe_domains, cfg.probe_answer_ipv4)
dns.start()
TcpAcceptor(TCP_ACCEPT_PORT).start()
eng = Engine(cfg, dp, hs, dns)
WebUI(cfg, StubAgent(), eng, hs, dp, lambda: None).start()
threading.Thread(target=eng.run, daemon=True).start()
while True:
    time.sleep(3600)
