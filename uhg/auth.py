"""Web UI authentication: password hashing, sessions, local-network checks.

Model:
  * No password configured yet ("setup mode"): the UI is open, but only to clients on a
    local network (RFC 1918 / ULA / link-local / loopback). The UI asks the first visitor to
    set a password.
  * Password configured: every API call needs a session cookie (from /api/login) or HTTP
    Basic auth (any user name, for scripts). Loopback may read /api/status unauthenticated
    (used by `uhg status`).

Passwords are stored as PBKDF2-SHA256 (stdlib only), never in plain text.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import secrets
import threading
import time

ITERATIONS = 200_000
SESSION_TTL_S = 30 * 86400
MIN_PASSWORD_LEN = 8
COOKIE = "uhg_session"

# 100.64.0.0/10 is the CGNAT range; the GRE tunnel (100.127.125.x) lives there. Never local.
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
# Host names a browser may use for the UI. Anything else with a dot is refused, which
# stops DNS-rebinding pages (evil.example resolving to this host) from driving the API.
LOCAL_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain", ".localhost")


def hash_password(pw: str, iterations: int = ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iterations)
    return "pbkdf2_sha256${}${}${}".format(iterations, base64.b64encode(salt).decode(),
                                           base64.b64encode(dk).decode())


def verify_password(pw: str, stored: str) -> bool:
    try:
        algo, it, salt, dk = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(salt), int(it))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


def is_local_client(addr: str, exclude_nets=()) -> bool:
    """True for loopback, private (RFC 1918/ULA) and link-local sources, minus excluded nets."""
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.version == 4 and ip in _CGNAT:
        return False
    for n in exclude_nets:
        try:
            if ip in ipaddress.ip_network(n, strict=False):
                return False
        except (ValueError, TypeError):
            continue
    return ip.is_loopback or ip.is_private or ip.is_link_local


def host_allowed(host_header: str, extra=()) -> bool:
    """Accept IP literals, single-label names, local suffixes and configured names."""
    host = (host_header or "").strip().lower()
    if host.startswith("["):                       # [v6]:port
        host = host[1:].split("]")[0]
    elif host.count(":") == 1:
        host = host.split(":")[0]
    if not host:
        return True                                # HTTP/1.0 clients; no rebinding vector
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if "." not in host.rstrip("."):
        return True
    h = host.rstrip(".")
    return h.endswith(LOCAL_SUFFIXES) or h in {e.lower() for e in extra}


class Sessions:
    """In-memory session tokens (a restart logs everyone out), plus login throttling."""

    def __init__(self, ttl: float = SESSION_TTL_S, clock=time.time):
        self.ttl, self.clock = ttl, clock
        self._s: dict[str, float] = {}
        self._fail: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def create(self) -> str:
        tok = secrets.token_urlsafe(32)
        with self._lock:
            now = self.clock()
            self._s = {k: v for k, v in self._s.items() if v > now}
            self._s[tok] = now + self.ttl
        return tok

    def valid(self, tok: str | None) -> bool:
        if not tok:
            return False
        with self._lock:
            exp = self._s.get(tok)
            return bool(exp and exp > self.clock())

    def drop(self, tok: str | None) -> None:
        with self._lock:
            self._s.pop(tok or "", None)

    def clear(self) -> None:
        with self._lock:
            self._s.clear()

    # 5 failures per client -> locked out for 60 s (doubles per further failure, max 15 min)
    def locked(self, client: str) -> float:
        with self._lock:
            n, until = self._fail.get(client, (0, 0.0))
            return max(0.0, until - self.clock())

    def failed(self, client: str) -> None:
        with self._lock:
            n, _ = self._fail.get(client, (0, 0.0))
            n += 1
            until = self.clock() + (min(900, 60 * 2 ** (n - 5)) if n >= 5 else 0)
            self._fail[client] = (n, until)

    def succeeded(self, client: str) -> None:
        with self._lock:
            self._fail.pop(client, None)
