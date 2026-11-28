"""Integration test: adopt the emulated U5G into a real UniFi Network controller.

Needs a TEST controller you run yourself (e.g. the official UniFi Network package or a
container) and admin creds. Never point it at a production controller: it adopts and
forgets a fake device.
  UHG_CTRL=https://127.0.0.1:8443 UHG_INFORM=http://127.0.0.1:8080/inform \
  UHG_USER=admin UHG_PASS=... python3 tests/it_controller_adoption.py
"""
import http.cookiejar
import json
import os
import ssl
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from uhg.agent import InformAgent  # noqa: E402
from uhg.config import Config, Hotspot, State  # noqa: E402
from uhg.payload import PayloadBuilder  # noqa: E402

CTRL = os.environ.get("UHG_CTRL", "https://127.0.0.1:8443")
MAC = os.environ.get("UHG_MAC", "74:ac:b9:aa:bb:%02x" % (int(time.time()) % 200 + 20))


class Api:
    def __init__(self):
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        self.op = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx),
                                              urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.call("/api/login", {"username": os.environ.get("UHG_USER", "admin"),
                                 "password": os.environ["UHG_PASS"]})

    def call(self, path, body=None):
        req = urllib.request.Request(CTRL + path, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        with self.op.open(req, timeout=15) as r:
            return json.load(r)["data"]

    def device(self):
        return next((d for d in self.call("/api/s/default/stat/device") if d["mac"] == MAC), None)


class FakeEngine:
    def status(self):
        return {"state": "STANDBY"}


class FakeHS:
    def __init__(self, cfg):
        self.cfg = cfg

    def status(self):
        return {"connected": False}

    def list(self):
        return self.cfg.hotspot_list()

    def configured(self):
        return True


def step(agent, n=1):
    for _ in range(n):
        agent.inform_once()
        time.sleep(min(agent.interval, 3))


def main():
    import logging; logging.basicConfig(level=os.environ.get("UHG_LOG", "WARNING"))
    api = Api()
    tmp = Path(tempfile.mkdtemp())
    cfg = Config(device_mac=MAC, inform_url=os.environ.get("UHG_INFORM", "http://127.0.0.1:8080/inform"),
                 lan_iface=os.environ.get("UHG_LAN", "lo"), wifi_iface="lo", hotspots=[Hotspot("iPhone", "secretpass").__dict__])
    state = State(tmp / "state.json")
    applied = []
    agent = InformAgent(cfg, state, PayloadBuilder(cfg, FakeEngine(), FakeHS(cfg)), on_system_cfg=applied.append)

    step(agent)
    assert agent.status == "pending", agent.status
    d = api.device()
    assert d and d["model"] == "UMBBE630" and not d["adopted"], d
    print("1. pending device visible:", d["name"], d["type"])

    api.call("/api/s/default/cmd/devmgr", {"cmd": "adopt", "mac": MAC})
    for _ in range(20):
        step(agent)
        if agent.status == "connected":
            break
    assert agent.status == "connected", (agent.status, agent.last_error)
    assert state.get("authkey") and state.get("authkey") != "ba86f2bbe107c7c57eb5f2690775c712"
    kv = applied[-1]
    assert kv["mbb.mode"] == "failover" and kv["mbb.gre.tunnel.ip"], kv
    print("2. adopted; system_cfg mbb.* =", {k: v for k, v in kv.items() if k.startswith("mbb")})

    time.sleep(1)
    d = api.device()
    assert d["adopted"] and d["state"] == 1, (d["adopted"], d["state"])
    print("3. controller shows Connected; mbb.state =", d.get("mbb", {}).get("state"))

    wan = [n for n in api.call("/api/s/default/rest/networkconf") if n.get("lan_tunnel_wan_device") == MAC]
    assert wan and wan[0]["ifname"].startswith("gre") and wan[0]["wan_load_balance_type"] == "failover-only", wan
    print("4. controller created WAN:", wan[0]["name"], wan[0]["ifname"], wan[0]["wan_ip"], "->", wan[0]["wan_gateway"])

    api.call("/api/s/default/cmd/sitemgr", {"cmd": "delete-device", "mac": MAC})
    for _ in range(4):
        step(agent)
        if not state.get("authkey"):
            break
    assert not state.get("authkey"), "agent did not drop its key after being forgotten"
    print("5. forgotten by controller -> agent back to default key, status", agent.status)
    print("PASS")


if __name__ == "__main__":
    main()
