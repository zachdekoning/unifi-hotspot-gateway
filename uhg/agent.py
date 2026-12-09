"""Inform client: makes this host look like an adopted UniFi U5G to the controller.

Adoption flow as observed with UniFi Network 10.6.x (see docs/architecture.md#3-adoption):

  1. inform with default key            -> HTTP 404 (device now "pending adoption")
  2. operator clicks Adopt; next inform -> setparam{mgmt_cfg: authkey=..., cfgversion=..., use_aes_gcm=true}
  3. inform with new authkey            -> setparam{mgmt_cfg, system_cfg (mbb.*), cfgversion}
  4. inform reporting that cfgversion   -> noop{interval: 10}   (device "Connected")
"""
from __future__ import annotations

import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Callable

from . import inform
from .config import Config, State, parse_kv
from . import sysinfo

log = logging.getLogger("uhg.agent")


class InformAgent:
    def __init__(self, cfg: Config, state: State,
                 payload_builder: Callable[[], dict],
                 on_system_cfg: Callable[[dict], None] = lambda c: None,
                 on_reset: Callable[[], None] = lambda: None,
                 firmware=None):
        self.cfg = cfg
        self.firmware = firmware          # FirmwareTracker (optional)
        self.state = state
        self.payload_builder = payload_builder
        self.on_system_cfg = on_system_cfg
        self.on_reset = on_reset
        self.mac = cfg.device_mac or sysinfo.iface_mac(cfg.lan_iface)
        self.interval = 10
        self.status = "starting"          # starting | unreachable | pending | adopting | connected
        self.last_inform = 0.0
        self.last_error = ""
        self.controller_url = ""
        self._bad_key_count = 0
        self._wake = threading.Event()
        self._stop = threading.Event()

    # ------------------------------------------------------------------ public
    def inform_now(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.inform_once()
            except Exception as e:  # never let the loop die
                self.last_error = str(e)
                log.exception("inform failed")
            self._wake.wait(self.interval)
            self._wake.clear()

    # ----------------------------------------------------------------- details
    def inform_urls(self) -> list[str]:
        if self.cfg.inform_url:
            return [self.cfg.inform_url]
        urls = []
        stored = self.state.get("inform_url")
        if stored:
            urls.append(stored)
        # Prefer the IPv4 gateway (the UniFi console): "unifi" may resolve to IPv6 only,
        # and the GRE underlay is IPv4.
        gw = sysinfo.default_gateway(self.cfg.lan_iface)
        if gw:
            urls.append(f"http://{gw}:8080/inform")
        urls.append("http://unifi:8080/inform")
        return list(dict.fromkeys(urls))

    def _key(self) -> str:
        return self.state.get("authkey") or inform.DEFAULT_AUTHKEY

    def build_payload(self, url: str) -> dict:
        p = self.payload_builder()
        adopted = bool(self.state.get("authkey"))
        p.update({
            "mac": self.mac,
            "default": not adopted,
            "inform_url": url,
            "cfgversion": self.state.get("cfgversion", "?"),
            "time": int(time.time()),
        })
        return p

    def inform_once(self) -> None:
        last_exc = None
        for url in self.inform_urls():
            key = self._key()
            body = json.dumps(self.build_payload(url)).encode()
            pkt = inform.encode(body, self.mac, key, gcm=self.state.get("use_aes_gcm", True))
            req = urllib.request.Request(url, data=pkt, method="POST", headers={
                "Content-Type": "application/x-binary", "User-Agent": "AirControl Agent v1.0"})
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    data = r.read()
            except urllib.error.HTTPError as e:
                self._handle_http_error(url, e.code)
                return
            except (urllib.error.URLError, socket.timeout, OSError) as e:
                last_exc = e
                continue
            self.last_inform = time.time()
            self.controller_url = url
            if self.state.get("inform_url") != url:
                self.state.update(inform_url=url)
            self._bad_key_count = 0
            if data[:4] == b"TNBU":
                self._handle_response(json.loads(inform.decode(data, key).payload))
            return
        self.status = "unreachable"
        self.last_error = f"no controller reachable ({last_exc})"
        log.warning(self.last_error)

    def _handle_http_error(self, url: str, code: int) -> None:
        self.controller_url = url
        self.last_inform = time.time()
        if code == 404:
            if self.state.get("authkey"):
                log.warning("controller no longer knows us (404) -> back to default key")
                self._reset()
            self.status = "pending"
            self.last_error = "waiting for adoption in UniFi Network"
        elif code == 400 and self.state.get("authkey"):
            self._bad_key_count += 1
            self.last_error = "controller could not decrypt inform"
            if self._bad_key_count >= 3:
                log.warning("authkey rejected 3x -> back to default key")
                self._reset()
        else:
            self.last_error = f"HTTP {code}"
        self.interval = 10

    def _reset(self) -> None:
        self.state.reset_adoption()
        self._bad_key_count = 0
        self.status = "pending"
        self.on_reset()

    def _handle_response(self, msg: dict) -> None:
        t = msg.get("_type")
        log.debug("inform reply %s", t)
        log.info("reply %s keys=%s", t, sorted(msg))
        if t == "noop":
            self.interval = max(2, int(msg.get("interval", 10)))
            # The controller sends system_cfg asynchronously after the authkey
            # (observed: setparam{mgmt_cfg} -> noop -> ... -> setparam{system_cfg}).
            if not self.state.get("authkey"):
                self.status = "pending"
            elif self.state.get("system_cfg"):
                self.status = "connected"
                self.last_error = ""
            else:
                self.status = "adopting"
                self.interval = min(self.interval, 3)
        elif t == "setparam":
            self._setparam(msg)
            self.interval = 1          # report new cfgversion right away
        elif t == "setdefault":
            log.warning("controller sent setdefault (device forgotten)")
            self._reset()
            self.interval = 5
        elif t == "reboot":
            log.info("controller requested reboot -> re-applying datapath")
            self.on_system_cfg(parse_kv(self.state.get("system_cfg", "")))
        elif t == "upgrade":
            # We are not a real U5G: never download or flash anything. But report the
            # requested version from now on, like a real device after rebooting into it;
            # otherwise UniFi keeps showing "Update available" (see firmware.py).
            version = msg.get("version")
            if self.firmware and self.firmware.accept_from_controller(version):
                log.info("controller requested firmware %s: reporting it (nothing is flashed)", version)
            else:
                log.warning("ignoring firmware upgrade request to %r", version)
            self.interval = 1          # report the new version right away
        elif t == "cmd":
            log.info("ignoring controller cmd %s", msg.get("cmd"))
        else:
            log.info("unhandled inform reply %r", t)

    def _setparam(self, msg: dict) -> None:
        upd = {}
        if "mgmt_cfg" in msg:
            mg = parse_kv(msg["mgmt_cfg"])
            upd["mgmt_cfg"] = msg["mgmt_cfg"]
            if mg.get("authkey"):
                upd["authkey"] = mg["authkey"]
                self.status = "adopting"
            if mg.get("cfgversion"):
                upd["cfgversion"] = mg["cfgversion"]
            if "use_aes_gcm" in mg:
                upd["use_aes_gcm"] = mg["use_aes_gcm"] == "true"
        if msg.get("cfgversion"):
            upd["cfgversion"] = msg["cfgversion"]
        if "system_cfg" in msg:
            upd["system_cfg"] = msg["system_cfg"]
        self.state.update(**upd)
        if "system_cfg" in msg:
            self.on_system_cfg(parse_kv(msg["system_cfg"]))
