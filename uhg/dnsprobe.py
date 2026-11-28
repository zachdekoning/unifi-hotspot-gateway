"""Standby DNS responder.

While the hotspot is down, every DNS query the UDM sends into the tunnel is DNAT'ed
here. Queries for configured probe domains (UniFi's DNS health monitor) get a
synthetic answer so the WAN stays "healthy"; anything else is a real client lookup
(UniFi has failed over) -> SERVFAIL and a trigger count.
"""
from __future__ import annotations

import collections
import ipaddress
import logging
import socket
import socketserver
import struct
import threading
import time

log = logging.getLogger("uhg.dns")

# Short TTL: the UDM caches our synthetic answer and then pings it; after we go ACTIVE it
# must re-resolve the real address quickly (the datapath also rewrites pings to it).
ANSWER_TTL = 5


def parse_qname(msg: bytes) -> tuple[str, int, int]:
    """Return (qname, qtype, end_offset) of the first question."""
    i, labels = 12, []
    while True:
        n = msg[i]
        if n == 0:
            i += 1
            break
        if n & 0xC0:
            raise ValueError("compression in question")
        labels.append(msg[i + 1:i + 1 + n].decode("ascii", "replace"))
        i += 1 + n
    qtype, _qclass = struct.unpack_from(">HH", msg, i)
    return ".".join(labels).lower(), qtype, i + 4


def build_reply(query: bytes, answer_ip: str | None) -> bytes:
    qid, flags = struct.unpack_from(">HH", query)
    _, qtype, qend = parse_qname(query)
    rd = flags & 0x0100
    if answer_ip is None:
        hdr = struct.pack(">HHHHHH", qid, 0x8000 | rd | 0x0080 | 2, 1, 0, 0, 0)   # SERVFAIL
        return hdr + query[12:qend]
    answers = b""
    an = 0
    if qtype == 1:  # A
        answers = struct.pack(">HHHIH", 0xC00C, 1, 1, ANSWER_TTL, 4) + ipaddress.IPv4Address(answer_ip).packed
        an = 1
    # AAAA/other: NOERROR with no data
    hdr = struct.pack(">HHHHHH", qid, 0x8000 | rd | 0x0080 | 0x0400, 1, an, 0, 0)
    return hdr + query[12:qend] + answers


class ProbeDNS:
    def __init__(self, listen_ip: str, port: int, probe_domains, answer_ip: str):
        self.listen_ip, self.port = listen_ip, port
        self.probe_domains = [d.lower().strip(".") for d in probe_domains]
        self.answer_ip = answer_ip
        self.probe_hits = 0
        self.other_hits = 0
        self.last_other = ""
        self.recent_other = collections.deque(maxlen=512)   # (monotonic time, qname)
        # Active mode: forward everything to the hotspot's resolvers, sourced from the
        # wlan address so policy rule 1002 sends it out through the hotspot.
        self.upstream: list[str] = []
        self.source_ip: str | None = None
        self._servers = []

    def is_probe(self, name: str) -> bool:
        return any(name == d or name.endswith("." + d) for d in self.probe_domains)

    def set_upstream(self, servers: list[str] | None, source_ip: str | None) -> None:
        self.upstream = []                    # from the hotspot's DHCP lease: keep valid IPv4 only
        for srv in servers or []:
            try:
                self.upstream.append(str(ipaddress.IPv4Address(str(srv).strip())))
            except ValueError:
                log.warning("ignoring invalid DNS server %r", srv)
        self.source_ip = source_ip
        log.info("DNS mode: %s", f"forward to {self.upstream} from {source_ip}" if self.upstream else "standby answers")

    def distinct_other_since(self, t0: float) -> int:
        return len({n for t, n in list(self.recent_other) if t >= t0})

    def _forward(self, data: bytes) -> bytes | None:
        for server in self.upstream:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.settimeout(2.5)
                if self.source_ip:
                    s.bind((self.source_ip, 0))
                s.sendto(data, (server, 53))
                rep, _ = s.recvfrom(4096)
                return rep
            except OSError:
                continue
            finally:
                s.close()
        return None

    def handle(self, data: bytes) -> bytes | None:
        try:
            name, _, _ = parse_qname(data)
        except Exception:
            return None
        probe = self.is_probe(name)
        if probe:
            self.probe_hits += 1
        else:
            self.other_hits += 1
            self.last_other = name
            self.recent_other.append((time.monotonic(), name))
        if self.upstream:
            rep = self._forward(data)
            if rep:
                return rep
        if probe:
            return build_reply(data, self.answer_ip)
        return build_reply(data, None)

    def start(self) -> None:
        outer = self

        class UDP(socketserver.BaseRequestHandler):
            def handle(self):
                data, sock = self.request
                rep = outer.handle(data)
                if rep:
                    sock.sendto(rep, self.client_address)

        class TCP(socketserver.StreamRequestHandler):
            def handle(self):
                hdr = self.rfile.read(2)
                if len(hdr) < 2:
                    return
                data = self.rfile.read(struct.unpack(">H", hdr)[0])
                rep = outer.handle(data)
                if rep:
                    self.wfile.write(struct.pack(">H", len(rep)) + rep)

        for cls, base in ((UDP, socketserver.ThreadingUDPServer), (TCP, socketserver.ThreadingTCPServer)):
            srv_cls = type("S", (base,), {"allow_reuse_address": True, "daemon_threads": True})
            srv = srv_cls(("0.0.0.0", self.port), cls)   # DNAT target; input chain limits exposure
            threading.Thread(target=srv.serve_forever, daemon=True, name=f"dns-{base.__name__}").start()
            self._servers.append(srv)
        log.info("probe DNS listening on :%d (probe domains %s)", self.port, self.probe_domains)

    def stop(self) -> None:
        for s in self._servers:
            s.shutdown()
            s.server_close()


class TcpAcceptor:
    """Standby responder for UniFi's TCP health checks (observed: SYNs to :443 every ~30 s).

    Completes the handshake and closes, which is all a connect-based check needs.
    """

    def __init__(self, port: int):
        self.port = port
        self.accepted = 0
        self._sock = None

    def start(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", self.port))
        s.listen(64)
        self._sock = s

        def loop():
            while True:
                try:
                    c, _ = s.accept()
                except OSError:
                    return
                self.accepted += 1
                c.close()

        threading.Thread(target=loop, daemon=True, name="tcp-accept").start()
        log.info("TCP health-check acceptor on :%d", self.port)

    def stop(self) -> None:
        if self._sock:
            self._sock.close()
