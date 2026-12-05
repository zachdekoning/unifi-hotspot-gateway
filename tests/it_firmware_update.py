"""Integration test: UniFi's "Update available" notice goes away (uhg/firmware.py).

Needs a TEST controller (same as it_controller_adoption.py) that can reach Ubiquiti's firmware
catalog, and internet access for this script (it queries the real catalog). Never point it at a
production controller: it adopts, upgrades and forgets a fake device.
  UHG_PASS=... python3 tests/it_firmware_update.py

What it shows:
  1. a gateway reporting an older firmware is flagged upgradable by the controller
  2. the daily catalog check finds the newest release and the flag clears
  3. clicking "Update" in UniFi (cmd upgrade) makes the gateway report that version; the flag
     clears and the device comes back Online without anything being flashed
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from it_controller_adoption import MAC, Api, FakeEngine, FakeHS  # noqa: E402
from uhg.agent import InformAgent  # noqa: E402
from uhg.config import Config, Hotspot, State  # noqa: E402
from uhg.firmware import FirmwareTracker, valid_version  # noqa: E402
from uhg.payload import PayloadBuilder  # noqa: E402

OLD = os.environ.get("UHG_OLD_FW", "7.5.3.19533")   # a real, older U5G Max release


def main():
    import logging
    logging.basicConfig(level=os.environ.get("UHG_LOG", "WARNING"))
    api = Api()
    tmp = Path(tempfile.mkdtemp())
    cfg = Config(device_mac=MAC, inform_url=os.environ.get("UHG_INFORM", "http://127.0.0.1:8080/inform"),
                 lan_iface=os.environ.get("UHG_LAN", "lo"), wifi_iface="lo",
                 hotspots=[Hotspot("iPhone", "secretpass").__dict__], firmware_version=OLD)
    state = State(tmp / "state.json")
    fw = FirmwareTracker(cfg, state)
    replies = []
    agent = InformAgent(cfg, state, PayloadBuilder(cfg, FakeEngine(), FakeHS(cfg), fw), firmware=fw)
    handle = agent._handle_response
    agent._handle_response = lambda m: (replies.append(m), handle(m))

    def informs(n=1):
        for _ in range(n):
            agent.inform_once()
            time.sleep(min(agent.interval, 2))

    def wait_dev(pred, what, n=30):
        for _ in range(n):
            informs()
            d = api.device()
            if d and pred(d):
                return d
        raise AssertionError(f"timed out waiting for {what}: " + json.dumps(
            {k: d.get(k) for k in ("state", "version", "upgradable", "upgrade_to_firmware")} if d else None))

    try:
        informs()
        api.call("/api/s/default/cmd/devmgr", {"cmd": "adopt", "mac": MAC})
        d = wait_dev(lambda d: d["state"] == 1 and d.get("adopted"), "adoption")
        d = wait_dev(lambda d: d.get("upgradable"), "upgradable flag")
        latest = d["upgrade_to_firmware"]
        assert valid_version(latest), latest
        print(f"1. reporting {d['version']}: controller says upgradable -> {latest}")

        got = fw.check_now()
        assert got == latest, f"catalog says {got}, controller says {latest}"
        d = wait_dev(lambda d: d["version"] == latest and not d.get("upgradable"), "flag to clear")
        print(f"2. catalog check -> {got}; controller: version {d['version']}, upgradable={d.get('upgradable')}")

        # Pretend an older build: the controller asked for nothing yet, catalog disabled.
        state.update(firmware_version=OLD, firmware_source="controller")
        d = wait_dev(lambda d: d["version"] == OLD and d.get("upgradable"), "flag after rollback")
        print(f"3. back on {OLD}: upgradable={d['upgradable']}; clicking Update in UniFi")
        replies.clear()
        api.call("/api/s/default/cmd/devmgr", {"cmd": "upgrade", "mac": MAC})
        d = wait_dev(lambda d: d["version"] == latest and not d.get("upgradable") and d["state"] == 1,
                     "upgrade to complete")
        up = next((m for m in replies if m.get("_type") == "upgrade"), None)
        assert up, [m.get("_type") for m in replies]
        print("   controller sent:", {k: up.get(k) for k in sorted(up) if k not in ("device_id",)})
        print(f"4. now reporting {d['version']}; upgradable={d.get('upgradable')}, state={d['state']} (Online)")
        assert fw.status()["source"] == "controller"
        print("PASS")
    finally:
        api.call("/api/s/default/cmd/sitemgr", {"cmd": "delete-device", "mac": MAC})
        for _ in range(3):
            agent.inform_once()


if __name__ == "__main__":
    main()
