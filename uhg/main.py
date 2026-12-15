"""uhg — UniFi Hotspot Gateway daemon.

    python3 -m uhg run          # daemon (systemd)
    python3 -m uhg status       # print local status JSON
    python3 -m uhg forget       # drop adoption state (back to default key)
    python3 -m uhg reset-password   # clear the web UI password (UI asks for a new one)
    python3 -m uhg url          # print the web UI URL(s)

Installed as /usr/local/sbin/uhg by install.sh.
"""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
import time
import urllib.request

from .agent import InformAgent
from .config import CONFIG_PATH, Config, State
from .datapath import DNS_PORT, TCP_ACCEPT_PORT, Datapath
from .dnsprobe import ProbeDNS, TcpAcceptor
from .engine import Engine
from .firmware import FirmwareTracker
from .hotspot import HotspotManager
from .payload import PayloadBuilder
from .web import WebUI

log = logging.getLogger("uhg")


class Daemon:
    def __init__(self, cfg: Config, state: State, datapath=None, hotspots=None):
        self.cfg, self.state = cfg, state
        self.dp = datapath or Datapath(cfg)
        self.hs = hotspots or HotspotManager(cfg)
        self.dns = ProbeDNS("0.0.0.0", DNS_PORT, cfg.probe_domains, cfg.probe_answer_ipv4)
        self.tcp = TcpAcceptor(TCP_ACCEPT_PORT)
        self.engine = Engine(cfg, self.dp, self.hs, self.dns)
        self.firmware = FirmwareTracker(cfg, state, on_change=lambda v: self.agent.inform_now())
        self.agent = InformAgent(cfg, state, PayloadBuilder(cfg, self.engine, self.hs, self.firmware),
                                 on_system_cfg=self.apply_system_cfg, on_reset=lambda: None,
                                 firmware=self.firmware)
        self.web = WebUI(cfg, self.agent, self.engine, self.hs, self.dp, self.hs.sync_profiles,
                         firmware=self.firmware)
        self._stop = threading.Event()

    def apply_system_cfg(self, kv: dict) -> None:
        mode = kv.get("mbb.mode", "failover")
        if mode != "failover":
            log.warning("controller set mbb.mode=%s; this gateway only implements 'failover' (LAN/GRE) mode", mode)
        self.dp.set_tunnel_params(kv.get("mbb.gre.tunnel.ip"), kv.get("mbb.gre.tunnel.netmask"))
        self.dp.ensure_gre()   # rebuilds only what changed
        if self.engine.state == "ACTIVE":
            hs = self.hs.status()
            self.dp.set_uplink(hs.get("ip"), hs.get("gateway"))
            self.dp.apply("active")
            self.dns.set_upstream(hs.get("dns") or [hs.get("gateway")], hs.get("ip"))
        else:
            self.dp.set_uplink(None, None)
            self.dp.apply("failed" if self.engine.state == "FAILED" else "standby")
        log.info("applied controller config: tunnel %s/%s", self.dp.gre_ip, self.dp.gre_mask)

    def maintain(self) -> None:
        """Re-create GRE if the LAN address/gateway changes."""
        while not self._stop.wait(30):
            try:
                self.dp.ensure_gre()
            except Exception:
                log.exception("GRE maintenance failed")

    def start(self) -> None:
        kv = {}
        from .config import parse_kv
        if self.state.get("system_cfg"):
            kv = parse_kv(self.state.get("system_cfg"))
        self.dp.set_tunnel_params(kv.get("mbb.gre.tunnel.ip"), kv.get("mbb.gre.tunnel.netmask"))
        self.dp.ensure_gre()
        self.dp.set_uplink(None, None)
        self.hs.disconnect()
        try:
            self.hs.sync_profiles()
        except Exception:
            log.exception("could not sync hotspot profiles")
        self.dns.start()
        self.tcp.start()
        self.web.start()
        for target, name in ((self.engine.run, "engine"), (self.agent.run, "inform"), (self.maintain, "maint"),
                             (self.firmware.run, "firmware")):
            threading.Thread(target=target, daemon=True, name=name).start()

    def stop(self) -> None:
        self._stop.set()
        self.engine.stop()
        self.agent.stop()
        self.firmware.stop()
        try:
            self.hs.disconnect()
        finally:
            self.dp.teardown()


def systemctl(*args: str) -> bool:
    """False if the command failed or there is no systemd here (e.g. in a container)."""
    import subprocess
    try:
        return subprocess.run(["systemctl", *args], check=False).returncode == 0
    except FileNotFoundError:
        return False


def web_urls(cfg: Config) -> list[str]:
    from . import sysinfo
    ip = (sysinfo.iface_ipv4(cfg.lan_iface) or ("",))[0]
    urls = [f"http://{ip}:{cfg.web_port}/"] if ip else []
    import socket
    # <hostname>.local only resolves when mDNS (avahi) is running on this host
    if systemctl("is-active", "--quiet", "avahi-daemon"):
        urls.append(f"http://{socket.gethostname()}.local:{cfg.web_port}/")
    return urls


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="uhg")
    ap.add_argument("cmd", choices=["run", "status", "forget", "reset-password", "url"], nargs="?", default="run")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config.load()
    if cfg.needs_save and CONFIG_PATH.exists():
        cfg.save()                       # one-time config migration (e.g. password -> hash)
    if a.cmd == "url":
        for u in web_urls(cfg):
            print(u)
        return 0
    if a.cmd == "reset-password":
        cfg.web_password_hash = cfg.web_password = ""
        cfg.save()
        if not systemctl("try-restart", "uhg"):
            print("restart uhg (or its container) now for this to take effect")
        print("web UI password cleared. Open the web UI from your local network to set a new one:")
        for u in web_urls(cfg):
            print("   ", u)
        return 0
    if a.cmd == "status":
        with urllib.request.urlopen(f"http://127.0.0.1:{cfg.web_port}/api/status", timeout=5) as r:
            print(json.dumps(json.load(r), indent=2))
        return 0
    state = State()
    if a.cmd == "forget":
        state.reset_adoption()
        print("adoption state cleared; restart uhg and adopt again in UniFi Network")
        return 0
    if not CONFIG_PATH.exists():
        cfg.save()
    d = Daemon(cfg, state)
    done = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: done.set())
    d.start()
    done.wait()
    log.info("shutting down")
    d.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
