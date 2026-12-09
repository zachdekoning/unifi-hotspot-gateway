"""Web UI + JSON API on :8088 (stdlib only). The page itself is uhg/ui.html.

Access model (see auth.py):
  * no password yet  -> open to local-network clients; the page asks to set one
  * password set     -> session cookie (POST /api/login) or HTTP Basic (any user, for scripts)
  * loopback may always GET /api/status (used by `uhg status`)
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import socket
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__, auth, sysinfo
from .config import Hotspot
from .datapath import MAX_MTU, MIN_MTU

log = logging.getLogger("uhg.web")

PAGE_PATH = Path(__file__).with_name("ui.html")
# Scripts only run with this response's nonce: even if markup were ever injected into the page,
# it could not execute (no inline event handlers in ui.html for the same reason).
CSP = ("default-src 'none'; script-src 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
MAX_BODY = 65536
MAX_PASSWORD_LEN = 256


class BadInput(ValueError):
    """Client sent an invalid value; the message is returned as a 400."""


def as_int(v, name: str, lo: int, hi: int) -> int:
    """Strict integer parsing: no bools, no floats/inf/nan, bounded."""
    if isinstance(v, bool) or not isinstance(v, (int, str)):
        raise BadInput(f"{name} must be a whole number")
    try:
        n = int(v, 10) if isinstance(v, str) else v
    except ValueError:
        raise BadInput(f"{name} must be a whole number") from None
    if not lo <= n <= hi:
        raise BadInput(f"{name} must be {lo}-{hi}")
    return n


def as_bool(v, name: str) -> bool:
    if not isinstance(v, bool):
        raise BadInput(f"{name} must be true or false")
    return v


def as_password(v, name: str = "password") -> str:
    if not isinstance(v, str):
        raise BadInput(f"{name} must be text")
    if len(v) > MAX_PASSWORD_LEN:
        raise BadInput(f"{name} is too long")
    return v


def valid_ssid(v) -> str:
    """802.11: 1-32 bytes. Control characters are refused (log forging, NM keyfile quirks)."""
    if not isinstance(v, str):
        raise BadInput("SSID must be text")
    ssid = v.strip()
    if not ssid or len(ssid.encode()) > 32:
        raise BadInput("SSIDs are 1-32 bytes")
    if any(ord(c) < 0x20 or 0x7f <= ord(c) < 0xa0 for c in ssid):
        raise BadInput("SSID contains control characters")
    return ssid


def valid_psk(v, ssid: str) -> str:
    """WPA passphrase: 8-63 printable ASCII, or a 64-hex-digit raw key ('' = open network)."""
    if not isinstance(v, str):
        raise BadInput(f"{ssid}: password must be text")
    if v == "":
        return v
    if len(v) == 64 and all(c in "0123456789abcdefABCDEF" for c in v):
        return v
    if not 8 <= len(v) <= 63 or any(not 0x20 <= ord(c) <= 0x7e for c in v):
        raise BadInput(f"{ssid}: WPA passwords are 8-63 printable ASCII characters")
    return v


OPEN_PATHS = {("GET", "/api/session"), ("POST", "/api/login"), ("POST", "/api/setup"), ("POST", "/api/logout")}


class WebUI:
    def __init__(self, cfg, agent, engine, hotspots, datapath, on_hotspots_changed, firmware=None):
        self.cfg, self.agent, self.engine, self.hs, self.dp = cfg, agent, engine, hotspots, datapath
        self.firmware = firmware
        self.on_hotspots_changed = on_hotspots_changed
        self.sessions = auth.Sessions()
        self._basic_ok: set[bytes] = set()   # digests of Basic passwords already verified
        self._pw_lock = threading.Lock()
        self.httpd = None
        self._started = time.time()
        self._wifi_net: list[str] = []
        self._wifi_t = -1e9

    # ------------------------------------------------------------------ password
    def check_password(self, pw: str) -> bool:
        if self.cfg.web_password_hash:
            return auth.verify_password(pw, self.cfg.web_password_hash)
        if self.cfg.web_password:                       # legacy/tests: plain text in memory
            return hmac.compare_digest(pw.encode(), self.cfg.web_password.encode())
        return False

    def set_password(self, pw: str) -> None:
        with self._pw_lock:
            self.cfg.web_password_hash = auth.hash_password(pw)
            self.cfg.web_password = ""
            self.cfg.save()
            self.sessions.clear()
            self._basic_ok.clear()

    def wifi_nets(self) -> list[str]:
        """The hotspot's own subnet never counts as 'local' (cached: nmcli is slow on small boards)."""
        now = time.monotonic()
        if now - self._wifi_t > 10:
            try:
                hs = self.hs.status()
                self._wifi_net = [f"{hs['ip']}/{hs.get('netmask', '255.255.255.0')}"] if hs.get("ip") else []
            except Exception:
                self._wifi_net = []
            self._wifi_t = now
        return self._wifi_net

    # ------------------------------------------------------------------ status
    def status(self) -> dict:
        now_m, now_w = time.monotonic(), time.time()
        eng = self.engine.status()
        eng["since_wall"] = now_w - (now_m - eng["since"])
        lan = sysinfo.iface_ipv4(self.cfg.lan_iface) or ("", "")
        fw = (self.firmware.status() if self.firmware else
              {"version": self.cfg.firmware_version, "source": "default", "auto": True, "checked_at": 0})
        return {
            "now": now_w,
            "engine": eng,
            "agent": {"status": self.agent.status, "controller_url": self.agent.controller_url,
                      "last_inform": self.agent.last_inform, "last_error": self.agent.last_error,
                      "model": f"{self.cfg.model_display} ({self.cfg.model}) fw {fw['version']}",
                      "mac": self.agent.mac},
            "firmware": fw,
            "tunnel": f"{self.cfg.gre_iface} {self.dp.gre_ip} ⇄ {self.dp.peer_ip} (remote {self.dp.remote_ip})",
            "tunnel_up": bool(self.dp.remote_ip),
            "hotspot": self.hs.status(),
            "hotspots_configured": len([h for h in self.hs.list() if h.enabled]),
            "counters": self.dp.counters(),
            "host": {"hostname": socket.gethostname(), "lan_iface": self.cfg.lan_iface, "lan_ip": lan[0],
                     "wifi_iface": self.cfg.wifi_iface, "version": __version__,
                     "uptime": sysinfo.uptime(), "service_uptime": int(now_w - self._started)},
        }

    def start(self) -> None:
        ui = self

        class H(BaseHTTPRequestHandler):
            server_version = "uhg/" + __version__
            sys_version = ""

            def log_message(self, fmt, *a):
                log.debug("%s " + fmt, self.address_string(), *a)

            # ---------------------------------------------------------- helpers
            def _send(self, code, obj=None, ctype="application/json", headers=None, nonce=None):
                body = obj.encode() if isinstance(obj, str) else json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", CSP.format(nonce=nonce or secrets.token_urlsafe(16)))
                for k, v in SECURITY_HEADERS.items():
                    self.send_header(k, v)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _err(self, status, msg, **extra):
                return self._send(status, {"error": msg, **extra})

            def _client(self) -> str:
                return self.client_address[0]

            def _local(self) -> bool:
                return auth.is_local_client(self._client(), ui.wifi_nets())

            def _token(self):
                c = SimpleCookie()
                try:
                    c.load(self.headers.get("Cookie", ""))
                except Exception:
                    return None
                m = c.get(auth.COOKIE)
                return m.value if m else None

            def _basic(self) -> str:
                """'' = no Basic header, 'ok', 'bad' (counted as a failed login) or 'locked'."""
                h = self.headers.get("Authorization", "")
                if not h.startswith("Basic "):
                    return ""
                try:
                    _, _, given = base64.b64decode(h[6:], validate=True).decode().partition(":")
                except Exception:
                    return "bad"
                d = hashlib.sha256(given.encode()).digest()
                if d in ui._basic_ok:
                    return "ok"
                if ui.sessions.locked(self._client()):
                    return "locked"
                if len(given) <= MAX_PASSWORD_LEN and ui.check_password(given):
                    ui._basic_ok.add(d)
                    ui.sessions.succeeded(self._client())
                    return "ok"
                ui.sessions.failed(self._client())
                log.warning("failed web UI login (HTTP Basic) from %s", self._client())
                return "bad"

            def _cookie(self, tok, max_age=auth.SESSION_TTL_S):
                return {"Set-Cookie": f"{auth.COOKIE}={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"}

            def _body(self):
                try:
                    n = int(self.headers.get("Content-Length", "0") or "0", 10)
                except ValueError:
                    raise BadInput("bad Content-Length") from None
                if not 0 <= n <= MAX_BODY:            # negative would make read() block until EOF
                    raise BadInput("body too large")
                if not n:
                    return {}
                try:
                    return json.loads(self.rfile.read(n))
                except (ValueError, UnicodeDecodeError, RecursionError):
                    raise BadInput("bad json") from None

            def _gate(self, method) -> str | None:
                """Return None if the request may proceed, else send the error and return 'x'."""
                if not auth.host_allowed(self.headers.get("Host", ""), ui.cfg.web_allowed_hosts):
                    self._err(403, "host name not allowed; add it to web_allowed_hosts in /etc/uhg/config.json")
                    return "x"
                path = self.path.split("?")[0]
                via_cookie_or_open = True
                if (method, path) in OPEN_PATHS:
                    pass
                elif not ui.cfg.password_set:
                    if not self._local():
                        self._err(403, "set a password from your local network first", code="setup_required")
                        return "x"
                elif ui.sessions.valid(self._token()):
                    pass
                elif (basic := self._basic()) == "ok":
                    via_cookie_or_open = False
                elif basic == "locked":
                    self._err(429, "too many attempts; try again later")
                    return "x"
                elif method == "GET" and path == "/api/status" and self._client() in ("127.0.0.1", "::1"):
                    pass
                else:
                    self._err(401, "login required", code="login_required")
                    return "x"
                # CSRF: browsers can only send JSON cross-site after a CORS preflight we never allow
                if method == "POST" and via_cookie_or_open and \
                        not self.headers.get("Content-Type", "").startswith("application/json"):
                    self._err(415, "Content-Type must be application/json")
                    return "x"
                return None

            def _safe(self, fn):
                try:
                    fn()
                except BadInput as e:
                    self._err(400, str(e))
                except Exception:
                    log.exception("web request %s %s failed", self.command, self.path.split("?")[0])
                    try:
                        self._err(500, "internal error")
                    except Exception:
                        pass

            def do_GET(self):
                self._safe(self._get)

            def do_POST(self):
                self._safe(self._post)

            # ---------------------------------------------------------- GET
            def _get(self):
                path = self.path.split("?")[0]
                if path in ("/", "/index.html"):
                    nonce = secrets.token_urlsafe(16)
                    page = PAGE_PATH.read_text().replace("<script>", f'<script nonce="{nonce}">')
                    return self._send(200, page, "text/html; charset=utf-8", nonce=nonce)
                if path == "/favicon.svg":
                    return self._send(200, FAVICON, "image/svg+xml")
                if not path.startswith("/api/"):
                    return self._err(404, "not found")
                if self._gate("GET"):
                    return
                if path == "/api/session":
                    pw = ui.cfg.password_set
                    return self._send(200, {
                        "password_set": pw,
                        "authenticated": (not pw and self._local()) or ui.sessions.valid(self._token()),
                        "local": self._local(),
                        "min_password_len": auth.MIN_PASSWORD_LEN,
                    })
                if path == "/api/status":
                    return self._send(200, ui.status())
                if path == "/api/settings":
                    return self._send(200, {"idle_timeout_s": ui.cfg.idle_timeout_s, "drain_s": ui.cfg.drain_s,
                                            "uplink_mtu": ui.cfg.uplink_mtu})
                if path == "/api/hotspots":
                    return self._send(200, [{"ssid": h.ssid, "priority": h.priority, "enabled": h.enabled,
                                             "has_psk": bool(h.psk)} for h in ui.hs.list()])
                self._err(404, "not found")

            # ---------------------------------------------------------- POST
            def _post(self):
                path = self.path.split("?")[0]
                if self._gate("POST"):
                    return
                b = self._body()
                if path == "/api/hotspots":
                    if not isinstance(b, list):
                        raise BadInput("expected a list of hotspots")
                elif not isinstance(b, dict):
                    raise BadInput("expected a JSON object")
                client = self._client()

                if path == "/api/setup":
                    if ui.cfg.password_set:
                        return self._err(409, "a password is already set; log in instead")
                    if not self._local():
                        return self._err(403, "the password can only be set from your local network")
                    pw = as_password(b.get("password", ""))
                    if len(pw) < auth.MIN_PASSWORD_LEN:
                        return self._err(400, f"password must be at least {auth.MIN_PASSWORD_LEN} characters")
                    ui.set_password(pw)
                    log.info("web UI password set from %s", client)
                    return self._send(200, {"ok": True}, headers=self._cookie(ui.sessions.create()))
                if path == "/api/login":
                    wait = ui.sessions.locked(client)
                    if wait:
                        return self._err(429, f"too many attempts; try again in {int(wait) + 1}s")
                    if not ui.cfg.password_set:
                        return self._err(409, "no password set yet")
                    if not ui.check_password(as_password(b.get("password", ""))):
                        ui.sessions.failed(client)
                        log.warning("failed web UI login from %s", client)
                        return self._err(401, "wrong password")
                    ui.sessions.succeeded(client)
                    return self._send(200, {"ok": True}, headers=self._cookie(ui.sessions.create()))
                if path == "/api/logout":
                    ui.sessions.drop(self._token())
                    return self._send(200, {"ok": True}, headers=self._cookie("", 0))
                if path == "/api/password":
                    if ui.sessions.locked(client):
                        return self._err(429, "too many attempts; try again later")
                    new = as_password(b.get("new", ""), "new password")
                    if ui.cfg.password_set and not ui.check_password(as_password(b.get("current", ""))):
                        ui.sessions.failed(client)
                        return self._err(403, "current password is wrong")
                    if len(new) < auth.MIN_PASSWORD_LEN:
                        return self._err(400, f"password must be at least {auth.MIN_PASSWORD_LEN} characters")
                    ui.set_password(new)                      # also logs out other sessions
                    log.info("web UI password changed from %s", client)
                    return self._send(200, {"ok": True}, headers=self._cookie(ui.sessions.create()))

                if path == "/api/hotspots":
                    if len(b) > 32:
                        raise BadInput("at most 32 hotspots")
                    old = {h.ssid: h for h in ui.hs.list()}
                    new, seen = [], set()
                    for item in b:
                        if not isinstance(item, dict):
                            raise BadInput("each hotspot must be an object")
                        ssid = valid_ssid(item.get("ssid"))
                        if ssid in seen:
                            raise BadInput(f"{ssid}: listed twice")
                        seen.add(ssid)
                        psk = item.get("psk")
                        if psk is None:                         # null = keep the stored password
                            psk = old[ssid].psk if ssid in old else ""
                        psk = valid_psk(psk, ssid)
                        prio = as_int(item.get("priority", 10), "priority", 0, 1000)
                        on = as_bool(item.get("enabled", True), "enabled")
                        new.append(Hotspot(ssid=ssid, psk=psk, priority=prio, enabled=on).__dict__)
                    ui.cfg.hotspots = new
                    ui.cfg.save()
                    threading.Thread(target=ui.on_hotspots_changed, daemon=True).start()
                    return self._send(200, {"ok": True})
                if path == "/api/settings":
                    # validate only what was sent: each setting can be changed on its own
                    idle, mtu = ui.cfg.idle_timeout_s, ui.cfg.uplink_mtu
                    if "idle_timeout_s" in b:
                        idle = as_int(b["idle_timeout_s"], "idle_timeout_s", 30, 3600)
                    if "uplink_mtu" in b:
                        mtu = as_int(b["uplink_mtu"], "uplink_mtu", 0, MAX_MTU)
                        if mtu and mtu < MIN_MTU:
                            raise BadInput(f"uplink_mtu must be 0 (auto) or {MIN_MTU}-{MAX_MTU}")
                    mtu_changed = mtu != ui.cfg.uplink_mtu
                    ui.cfg.idle_timeout_s = idle      # engine reads cfg live
                    ui.cfg.uplink_mtu = mtu
                    ui.cfg.save()
                    if mtu_changed:
                        ui.engine.mtu_setting_changed()
                    return self._send(200, {"ok": True, "idle_timeout_s": idle, "uplink_mtu": mtu})
                if path == "/api/scan":
                    return self._send(200, ui.hs.scan())
                if path == "/api/test":
                    secs = as_int(b.get("seconds", 600), "seconds", 60, 3600)
                    ui.engine.force_active(secs)
                    return self._send(200, {"ok": True})
                if path == "/api/test/cancel":
                    ui.engine.cancel_force()
                    return self._send(200, {"ok": True})
                self._err(404, "not found")

        self.httpd = ThreadingHTTPServer((self.cfg.web_listen, self.cfg.web_port), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name="web").start()
        log.info("web UI on http://%s:%d/%s", self.cfg.web_listen, self.cfg.web_port,
                 "" if self.cfg.password_set else " (no password yet: open to local network, asks to set one)")


FAVICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="8" fill="#006fff"/>'
           '<path d="M9 14a10 10 0 0 1 14 0M12 17.5a5.5 5.5 0 0 1 8 0" fill="none" stroke="#fff" stroke-width="2.4" '
           'stroke-linecap="round"/><circle cx="16" cy="21.5" r="2" fill="#fff"/></svg>')
