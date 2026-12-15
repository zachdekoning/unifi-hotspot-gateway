import json
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from uhg import inform, dnsprobe  # noqa: E402
from uhg.config import parse_kv  # noqa: E402
from uhg.payload import pseudo_iccid, rssi_percent  # noqa: E402

KEY = "174026603942e50e7b092b4682726273"


class InformCodec(unittest.TestCase):
    def test_roundtrip_gcm(self):
        pkt = inform.encode(b'{"a":1}', "74:ac:b9:aa:bb:01", KEY, gcm=True)
        self.assertEqual(pkt[:4], b"TNBU")
        _, mac, flags, _, dver, length = inform.parse_header(pkt)
        self.assertEqual(flags, inform.FLAG_ENCRYPTED | inform.FLAG_GCM | inform.FLAG_ZLIB)
        self.assertEqual(dver, 1)
        self.assertEqual(length, len(pkt) - 40)
        self.assertEqual(inform.decode(pkt, KEY).payload, b'{"a":1}')

    def test_roundtrip_cbc(self):
        pkt = inform.encode(b"x" * 100, "74:ac:b9:aa:bb:01", KEY, gcm=False, compress=False)
        self.assertEqual(inform.decode(pkt, KEY).payload, b"x" * 100)

    def test_gcm_header_is_authenticated(self):
        pkt = bytearray(inform.encode(b"{}", "74:ac:b9:aa:bb:01", KEY))
        pkt[9] ^= 1  # flip a MAC bit
        with self.assertRaises(inform.InformError):
            inform.decode(bytes(pkt), KEY)

    def test_wrong_key(self):
        pkt = inform.encode(b"{}", "74:ac:b9:aa:bb:01", KEY)
        with self.assertRaises(inform.InformError):
            inform.decode(pkt, inform.DEFAULT_AUTHKEY)

    def test_controller_style_response(self):
        # Controller responses: flags=9 (encrypted+gcm), uncompressed.
        mac = inform.mac_bytes("74:ac:b9:aa:bb:01")
        iv = bytes(range(16))
        body = json.dumps({"_type": "noop", "interval": 10}).encode()
        hdr = inform._header(mac, 9, iv, len(body) + 16)
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        pkt = hdr + AESGCM(bytes.fromhex(KEY)).encrypt(iv, body, hdr)
        self.assertEqual(json.loads(inform.decode(pkt, KEY).payload)["_type"], "noop")


def dns_query(name: str, qtype: int = 1) -> bytes:
    q = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0"
    return struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0) + q + struct.pack(">HH", qtype, 1)


class DNS(unittest.TestCase):
    def setUp(self):
        self.d = dnsprobe.ProbeDNS("127.0.0.1", 0, ["ui.com"], "203.0.113.10")

    def test_probe_domain_answered(self):
        r = self.d.handle(dns_query("ui.com"))
        qid, flags, qd, an, _, _ = struct.unpack_from(">HHHHHH", r)
        self.assertEqual((qid, flags & 0xF, an), (0x1234, 0, 1))
        self.assertTrue(r.endswith(bytes([203, 0, 113, 10])))
        self.assertEqual(self.d.probe_hits, 1)

    def test_subdomain_is_probe(self):
        self.d.handle(dns_query("ping.ui.com"))
        self.assertEqual(self.d.probe_hits, 1)

    def test_other_domain_servfail_counts(self):
        r = self.d.handle(dns_query("netflix.com"))
        self.assertEqual(struct.unpack_from(">H", r, 2)[0] & 0xF, 2)
        self.assertEqual(self.d.other_hits, 1)
        self.assertEqual(self.d.last_other, "netflix.com")

    def test_aaaa_nodata(self):
        r = self.d.handle(dns_query("ui.com", 28))
        self.assertEqual(struct.unpack_from(">HHHHHH", r)[3], 0)


IPHONE_DHCP = """DHCP4.OPTION[4]:domain_name_servers = 172.20.10.1
DHCP4.OPTION[10]:requested_domain_name_servers = 1
DHCP4.OPTION[20]:requested_routers = 1
DHCP4.OPTION[25]:routers = 172.20.10.1
"""


class Misc(unittest.TestCase):
    def test_iw_unescape(self):
        from uhg.hotspot import iw_unescape
        self.assertEqual(iw_unescape("Alex\\xe2\\x80\\x99s iPhone"), "Alex\u2019s iPhone")
        self.assertEqual(iw_unescape("Plain SSID"), "Plain SSID")

    def test_dhcp_option_anchored(self):
        from uhg.hotspot import dhcp_option
        self.assertEqual(dhcp_option(IPHONE_DHCP, "routers"), "172.20.10.1")
        self.assertEqual(dhcp_option(IPHONE_DHCP, "domain_name_servers"), "172.20.10.1")
        self.assertEqual(dhcp_option(IPHONE_DHCP, "missing"), "")

    def test_payload_reports_host_netmask(self):
        # Avoids UniFi's SSH adoption path for devices on the controller's own subnet.
        from uhg.config import Config
        from uhg.payload import PayloadBuilder

        class E:
            def status(self):
                return {"state": "STANDBY"}

        class H:
            def status(self):
                return {"connected": False}

            def list(self):
                return []

            def configured(self):
                return False

        p = PayloadBuilder(Config(device_mac="74:ac:b9:00:00:01", lan_iface="lo", wifi_iface="lo"), E(), H())()
        self.assertEqual(p["netmask"], "255.255.255.255")
        self.assertEqual(p["mbb"]["radio"]["mcc_cc2"], "US")

    def test_parse_kv(self):
        kv = parse_kv("# c\nmbb.mode=failover\nmbb.gre.tunnel.ip=100.127.125.128\nbad\n")
        self.assertEqual(kv, {"mbb.mode": "failover", "mbb.gre.tunnel.ip": "100.127.125.128"})

    def test_iccid(self):
        i = pseudo_iccid("iPhone")
        self.assertEqual((len(i), i[:2]), (19, "89"))
        self.assertEqual(i, pseudo_iccid("iPhone"))

    def test_rssi(self):
        self.assertEqual((rssi_percent(-50), rssi_percent(-100), rssi_percent(-20)), (100, 0, 100))


class Auth(unittest.TestCase):
    def test_hash_roundtrip(self):
        from uhg import auth
        h = auth.hash_password("correct horse", iterations=1000)
        self.assertTrue(h.startswith("pbkdf2_sha256$1000$"))
        self.assertTrue(auth.verify_password("correct horse", h))
        self.assertFalse(auth.verify_password("wrong", h))
        self.assertFalse(auth.verify_password("x", "garbage"))

    def test_local_client(self):
        from uhg.auth import is_local_client as L
        for a in ("127.0.0.1", "192.168.1.20", "10.1.2.3", "172.16.0.9", "fe80::1", "fd00::5", "::1",
                  "::ffff:192.168.1.5"):
            self.assertTrue(L(a), a)
        for a in ("8.8.8.8", "100.127.125.129", "100.64.0.1", "2001:4860::1", "bogus"):
            self.assertFalse(L(a), a)
        self.assertFalse(L("172.20.10.5", ["172.20.10.2/255.255.255.240"]))   # the hotspot's own subnet

    def test_host_allowed(self):
        from uhg.auth import host_allowed as A
        for h in ("192.168.1.50:8088", "[fe80::1]:8088", "uhg:8088", "uhg.local", "gw.home.arpa:8088", ""):
            self.assertTrue(A(h), h)
        for h in ("evil.example:8088", "attacker.com"):
            self.assertFalse(A(h), h)
        self.assertTrue(A("gw.example.net", ["gw.example.net"]))

    def test_login_throttle(self):
        from uhg.auth import Sessions
        t = [0.0]
        s = Sessions(clock=lambda: t[0])
        for _ in range(4):
            s.failed("c")
        self.assertEqual(s.locked("c"), 0)
        s.failed("c")
        self.assertGreater(s.locked("c"), 0)
        t[0] += 61
        self.assertEqual(s.locked("c"), 0)

    def test_config_v2_password_migrated_to_hash(self):
        import tempfile
        from uhg import auth
        from uhg.config import Config
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            p.write_text(json.dumps({"config_version": 2, "web_password": "oldsecret1", "idle_timeout_s": 90}))
            c = Config.load(p)
            self.assertTrue(c.needs_save)
            self.assertEqual((c.web_password, c.config_version, c.idle_timeout_s), ("", 3, 90))
            self.assertTrue(auth.verify_password("oldsecret1", c.web_password_hash))
            self.assertTrue(c.password_set)
            self.assertFalse(Config().password_set)


class ExternalValues(unittest.TestCase):
    """Controller- and DHCP-supplied values end up in shlex-split `ip` commands."""

    def test_ipv4_or_none(self):
        from uhg.datapath import ipv4_or_none
        self.assertEqual(ipv4_or_none("172.20.10.1"), "172.20.10.1")
        for bad in ("172.20.10.1 dev eth0", "1.2.3.4; reboot", "", None, "::1", "1.2.3.4/24", "$(id)"):
            self.assertIsNone(ipv4_or_none(bad), bad)

    def test_set_uplink_rejects_injected_gateway(self):
        from uhg.config import Config
        from uhg.datapath import Datapath, Runner
        dp = Datapath(Config(), runner=Runner(dry=True)) if "runner" in Datapath.__init__.__code__.co_varnames \
            else Datapath(Config(), gre_kind="existing")
        dp.run = Runner(dry=True)
        dp.set_uplink("172.20.10.2", "172.20.10.1 table main")
        self.assertFalse(any("default via" in c for c in dp.run.history), dp.run.history)
        dp.set_tunnel_params("100.127.125.128 dev eth0", "255.255.255.254; x")
        self.assertEqual((dp.gre_ip, dp.gre_mask), (Config().gre_local_ip, Config().gre_netmask))

    def test_dns_upstream_filtered(self):
        d = dnsprobe.ProbeDNS("127.0.0.1", 0, ["ui.com"], "203.0.113.10")
        d.set_upstream(["172.20.10.1", "evil host", "", "::1"], "172.20.10.2")
        self.assertEqual(d.upstream, ["172.20.10.1"])


class HostFirewall(unittest.TestCase):
    """Tailscale and Docker drop tunnel traffic unless gre1 is accepted in their chains."""

    def _history(self, check_rc):
        import subprocess
        from uhg.config import Config
        from uhg.datapath import Datapath
        history = []

        def run(cmd, check=False, stdin=None):
            history.append(cmd)
            return subprocess.CompletedProcess([], check_rc if " -C " in cmd else 0, "", "")
        Datapath(Config(), run=run, gre_kind="existing")._pass_host_firewall()
        return [c for c in history if " -I " in c]

    def test_missing_rules_are_inserted(self):
        self.assertEqual(self._history(1), ["iptables -w 5 -I ts-input -i gre1 -j ACCEPT",
                                            "iptables -w 5 -I DOCKER-USER -i gre1 -j ACCEPT",
                                            "iptables -w 5 -I DOCKER-USER -o gre1 -j ACCEPT"])

    def test_existing_rules_are_not_duplicated(self):
        self.assertEqual(self._history(0), [])


class DeviceMAC(unittest.TestCase):
    """A different MAC is a different device to UniFi: the old adoption must not survive it."""
    HOST, OWN = "74:ac:b9:00:00:01", "02:11:22:33:44:55"

    def setUp(self):
        import tempfile
        from uhg.config import Config, State
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg, self.state = Config(), State(Path(tmp.name) / "state.json")
        self.state.update(authkey="k", adopted=True)

    def _set(self, mac, current):
        from uhg.config import set_device_mac
        return set_device_mac(self.cfg, self.state, mac, current)

    def test_new_mac_resets_adoption(self):
        self.assertTrue(self._set("02-11-22-33-44-55", self.HOST))
        self.assertEqual(self.cfg.device_mac, self.OWN)
        self.assertIsNone(self.state.get("authkey"))

    def test_same_mac_keeps_adoption(self):
        self.assertFalse(self._set(self.OWN.upper(), self.OWN))
        self.assertFalse(self._set(self.HOST, self.HOST.upper()))
        self.assertEqual(self.state.get("authkey"), "k")

    def test_invalid_mac_changes_nothing(self):
        for mac in ("", "nonsense", "02:11:22:33:44", "00:00:00:00:00:00", "03:11:22:33:44:55", self.OWN + "\nx"):
            with self.subTest(mac), self.assertRaises(ValueError):
                self._set(mac, self.HOST)
        self.assertEqual((self.cfg.device_mac, self.state.get("authkey")), ("", "k"))


class NoSystemd(unittest.TestCase):
    def test_cli_works_without_systemctl(self):
        from unittest import mock
        from uhg import main
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("systemctl")):
            self.assertFalse(main.systemctl("is-active", "x"))


class PathMTU(unittest.TestCase):
    """Hotspot path MTU: probing, route MTU lock and MSS clamp."""

    class FakePath:
        """Runner stand-in: DF pings fit when size + 28 <= path_mtu; records commands."""

        def __init__(self, path_mtu, icmp=True):
            self.path_mtu, self.icmp, self.history = path_mtu, icmp, []

        def __call__(self, cmd, check=False, stdin=None):
            import re
            import subprocess
            self.history.append(cmd)
            rc = 0
            m = re.search(r"-s (\d+)", cmd)
            if cmd.startswith("ping") and m:
                rc = 0 if self.icmp and int(m.group(1)) + 28 <= self.path_mtu else 1
            return subprocess.CompletedProcess(cmd, rc, "", "")

    def dp(self, path_mtu=1500, icmp=True):
        from uhg.config import Config
        from uhg.datapath import Datapath
        dp = Datapath(Config(), gre_kind="existing")
        dp.run = self.FakePath(path_mtu, icmp)
        dp.set_uplink("172.20.10.2", "172.20.10.1")
        return dp

    def test_probe_finds_path_mtu(self):
        for real in (1280, 1281, 1400, 1428, 1472, 1499, 1500):
            dp = self.dp(real)
            self.assertEqual(dp.probe_path_mtu("1.1.1.1"), real, real)
            h = dp.run.history
            self.assertTrue(any(c.startswith("ip route replace 1.1.1.1/32 via 172.20.10.1") for c in h))
            self.assertTrue(h[-2].startswith("ip route del 1.1.1.1/32"), h[-2:])   # temp route removed
            self.assertTrue(all("-I 172.20.10.2" in c for c in h if c.startswith("ping")))
            self.assertLessEqual(sum(c.startswith("ping") for c in h), 2 * 12)

    def test_probe_inconclusive(self):
        self.assertIsNone(self.dp(1500, icmp=False).probe_path_mtu("1.1.1.1"))   # target drops ICMP
        self.assertIsNone(self.dp(1200).probe_path_mtu("1.1.1.1"))               # below the floor
        dp = self.dp()
        dp.set_uplink(None, None)
        self.assertIsNone(dp.probe_path_mtu("1.1.1.1"))                          # not connected
        self.assertIsNone(self.dp().probe_path_mtu("1.1.1.1; reboot"))

    def test_route_lock_and_mss_clamp(self):
        dp = self.dp()
        self.assertIn("table 100 mtu lock 1280", next(c for c in dp.run.history if "default via" in c))
        self.assertIn("maxseg size > 1240 tcp option maxseg size set 1240", dp.ruleset("active"))
        dp.mode = "active"
        dp.set_uplink_mtu(1428)
        h = dp.run.history
        self.assertTrue(any("default via 172.20.10.1" in c and c.endswith("mtu lock 1428") for c in h))
        self.assertIn("maxseg size set 1388", dp.ruleset("active"))
        dp.set_uplink_mtu(1500)                    # the tunnel (1476) is narrower then
        self.assertIn("maxseg size set 1436", dp.ruleset("active"))
        dp.set_uplink_mtu(100)                     # clamped to the floor
        self.assertEqual(dp.uplink_mtu, 1280)

    def test_engine_auto_and_manual(self):
        import time as _t
        from uhg.config import Config
        from uhg.engine import Engine
        dp = self.dp(1428)
        cfg = Config()
        eng = Engine(cfg, dp, hotspots=None)
        eng.state = "ACTIVE"
        eng.mtu_setting_changed()                  # auto
        for _ in range(100):
            if eng.mtu_source != "detecting":
                break
            _t.sleep(0.02)
        self.assertEqual((dp.uplink_mtu, eng.mtu_source), (1428, "detected"))
        cfg.uplink_mtu = 1300
        eng.mtu_setting_changed()
        self.assertEqual((dp.uplink_mtu, eng.mtu_source), (1300, "manual"))
        # a probe that finishes after the hotspot was left is discarded
        cfg.uplink_mtu = 0
        gen = eng._uplink_gen
        eng._uplink_gen += 1
        eng._probe_mtu(gen)
        self.assertEqual(dp.uplink_mtu, 1300)


class WebFlow(unittest.TestCase):
    """First-run setup, login, cookie/Basic auth and CSRF checks against the real handler."""

    def setUp(self):
        import time as _t
        from uhg.config import Config
        from uhg.web import WebUI

        class Agent:
            status, controller_url, last_inform, last_error, mac = "connected", "x", _t.time(), "", "00:00:00:00:00:01"

        class Eng:
            def status(self):
                return {"state": "STANDBY", "since": _t.monotonic(), "reason": "", "events": [],
                        "activations": 0, "forced": False}

            def cancel_force(self):
                pass

            def force_active(self, seconds):
                self.forced = seconds

            def mtu_setting_changed(self):
                self.mtu_changes = getattr(self, "mtu_changes", 0) + 1

        class Hs:
            def status(self):
                return {"connected": False}

            def list(self):
                return []

        class Dp:
            gre_ip = peer_ip = remote_ip = ""

            def counters(self):
                return {"fwd_bytes": 0}

        self.cfg = Config(lan_iface="lo", wifi_iface="lo", web_listen="127.0.0.1", web_port=0)
        self.cfg.save = lambda *a, **k: None
        self.ui = WebUI(self.cfg, Agent(), Eng(), Hs(), Dp(), lambda: None)
        self.ui.start()
        self.base = "http://127.0.0.1:%d" % self.ui.httpd.server_address[1]

    def tearDown(self):
        self.ui.httpd.shutdown()
        self.ui.httpd.server_close()

    def req(self, path, body=None, headers=None, ctype="application/json"):
        import urllib.error
        import urllib.request
        h = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = ctype
        r = urllib.request.Request(self.base + path, data=data, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read() or b"null"), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null"), e.headers

    def test_flow(self):
        import base64 as b64
        st, d, _ = self.req("/api/session")
        self.assertEqual((st, d["password_set"], d["authenticated"], d["local"]), (200, False, True, True))
        self.assertEqual(self.req("/api/hotspots")[0], 200)                      # open before setup
        self.assertEqual(self.req("/api/setup", {"password": "short"})[0], 400)
        st, _, h = self.req("/api/setup", {"password": "goodpassword"})
        self.assertEqual(st, 200)
        cookie = h["Set-Cookie"].split(";")[0]
        self.assertIn("HttpOnly", h["Set-Cookie"])
        self.assertEqual(self.req("/api/setup", {"password": "another123"})[0], 409)
        self.assertEqual(self.req("/api/hotspots")[0], 401)                      # now protected
        self.assertEqual(self.req("/api/hotspots", headers={"Cookie": cookie})[0], 200)
        basic = {"Authorization": "Basic " + b64.b64encode(b"admin:goodpassword").decode()}
        self.assertEqual(self.req("/api/hotspots", headers=basic)[0], 200)
        self.assertEqual(self.req("/api/status")[0], 200)                        # loopback read
        self.assertEqual(self.req("/api/login", {"password": "nope"})[0], 401)
        st, _, h = self.req("/api/login", {"password": "goodpassword"})
        self.assertEqual(st, 200)
        # CSRF: cookie-authenticated non-JSON POST refused
        self.assertEqual(self.req("/api/test/cancel", {}, {"Cookie": cookie}, ctype="text/plain")[0], 415)
        self.assertEqual(self.req("/api/test/cancel", {}, basic, ctype="application/x-www-form-urlencoded")[0], 200)
        # DNS rebinding: foreign host names refused
        self.assertEqual(self.req("/api/hotspots", headers={"Cookie": cookie, "Host": "evil.example"})[0], 403)
        # password change logs out old sessions
        self.assertEqual(self.req("/api/password", {"current": "bad", "new": "newpassword"}, {"Cookie": cookie})[0], 403)
        st, _, h = self.req("/api/password", {"current": "goodpassword", "new": "newpassword"}, {"Cookie": cookie})
        self.assertEqual(st, 200)
        self.assertEqual(self.req("/api/hotspots", headers={"Cookie": cookie})[0], 401)
        self.assertEqual(self.req("/api/hotspots", headers={"Cookie": h["Set-Cookie"].split(";")[0]})[0], 200)
        self.assertFalse(self.cfg.web_password)
        self.assertTrue(self.cfg.web_password_hash.startswith("pbkdf2_sha256$"))

    def test_bad_input_is_400_not_crash(self):
        cases = [
            ("/api/hotspots", [{"ssid": "a", "enabled": "false"}]),          # string is not a bool
            ("/api/hotspots", [{"ssid": "a", "priority": "1e9"}]),
            ("/api/hotspots", [{"ssid": "a", "priority": True}]),
            ("/api/hotspots", [{"ssid": "a\nFAKE LOG LINE"}]),                # control chars
            ("/api/hotspots", [{"ssid": "x" * 33}]),
            ("/api/hotspots", [{"ssid": "a", "psk": "pässwörd1"}]),          # non-ASCII passphrase
            ("/api/hotspots", [{"ssid": "a", "psk": 12345678}]),
            ("/api/hotspots", [{"ssid": ["list"]}]),
            ("/api/hotspots", [{"ssid": "a"}] * 33),
            ("/api/hotspots", {"ssid": "a"}),
            ("/api/settings", {"idle_timeout_s": 10 ** 400}),
            ("/api/settings", {"idle_timeout_s": 29}),
            ("/api/settings", {"uplink_mtu": 1279}),
            ("/api/settings", {"uplink_mtu": 1501}),
            ("/api/settings", {"uplink_mtu": -1}),
            ("/api/settings", {"uplink_mtu": "auto"}),
            ("/api/settings", ["x"]),
            ("/api/setup", {"password": ["x"]}),
            ("/api/setup", {"password": "x" * 300}),
        ]
        for path, body in cases:
            self.assertEqual(self.req(path, body)[0], 400, (path, body))
        # JSON "Infinity"/"NaN" decode to floats in Python: must be refused, not crash
        for raw in (b'{"seconds": Infinity}', b'{"seconds": NaN}', b'{"seconds": 1.5}'):
            import urllib.error
            import urllib.request
            r = urllib.request.Request(self.base + "/api/test", data=raw, headers={"Content-Type": "application/json"})
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(r, timeout=5)
            self.assertEqual(e.exception.code, 400, raw)
        # valid edge cases are accepted
        ok = [{"ssid": "<img src=x onerror=alert(1)>", "psk": "a" * 64, "priority": 1000, "enabled": False},
              {"ssid": "Alex’s iPhone", "psk": "pass word ~!", "priority": "5"}]
        self.assertEqual(self.req("/api/hotspots", ok)[0], 200)
        self.assertEqual(self.cfg.hotspots[0]["ssid"], "<img src=x onerror=alert(1)>")
        self.assertEqual(self.req("/api/settings", {"uplink_mtu": 1400})[1]["uplink_mtu"], 1400)
        self.assertEqual(self.req("/api/settings", {"idle_timeout_s": 60})[1]["uplink_mtu"], 1400)   # kept
        self.assertEqual(self.req("/api/settings", {"uplink_mtu": 0})[0], 200)
        self.assertEqual((self.cfg.uplink_mtu, self.ui.engine.mtu_changes), (0, 2))
        self.assertEqual(self.req("/api/settings")[1]["uplink_mtu"], 0)

    def test_negative_content_length_does_not_hang(self):
        import socket
        port = self.ui.httpd.server_address[1]
        with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
            s.sendall(b"POST /api/settings HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                      b"Content-Length: -1\r\n\r\n")
            self.assertIn(b" 400 ", s.recv(200))

    def test_basic_auth_is_throttled(self):
        import base64 as b64
        self.assertEqual(self.req("/api/setup", {"password": "goodpassword"})[0], 200)
        bad = {"Authorization": "Basic " + b64.b64encode(b"admin:guess").decode()}
        codes = [self.req("/api/hotspots", headers=bad)[0] for _ in range(6)]
        self.assertEqual(codes[:5], [401] * 5)
        self.assertEqual(codes[5], 429)
        good = {"Authorization": "Basic " + b64.b64encode(b"admin:goodpassword").decode()}
        self.assertEqual(self.req("/api/hotspots", headers=good)[0], 429)   # locked even with the right one
        self.assertEqual(self.req("/api/login", {"password": "goodpassword"})[0], 429)

    def test_page_has_strict_csp(self):
        import re
        import urllib.request
        with urllib.request.urlopen(self.base + "/", timeout=5) as r:
            page, csp = r.read().decode(), r.headers["Content-Security-Policy"]
        nonce = re.search(r"script-src 'nonce-([^']+)'", csp).group(1)
        self.assertNotIn("unsafe-inline", csp.split("script-src")[1].split(";")[0])
        self.assertEqual(re.findall(r"<script\b[^>]*>", page), [f'<script nonce="{nonce}">'])
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", page), "inline event handler in ui.html")

    def test_page_served(self):
        import urllib.request
        with urllib.request.urlopen(self.base + "/", timeout=5) as r:
            self.assertIn(b"Hotspot Gateway", r.read())
            self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])


class Firmware(unittest.TestCase):
    """Reported firmware follows what UniFi considers newest (see uhg/firmware.py)."""

    def setUp(self):
        import tempfile
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        from uhg.config import Config, State
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(firmware_version="8.0.4.19980")
        self.state = State(Path(self.tmp.name) / "state.json")
        self.catalog = {"_embedded": {"firmware": []}}
        self.requests = []
        test = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                test.requests.append(self.path)
                body = json.dumps(test.catalog).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.changes = []
        self.fw = self._tracker()

    def _tracker(self, url=None):
        from uhg.firmware import FirmwareTracker
        url = url or f"http://127.0.0.1:{self.httpd.server_port}/api/firmware-newest"
        return FirmwareTracker(self.cfg, self.state, catalog_url=url, on_change=self.changes.append)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def rec(self, major, minor, patch, build, platform="UMBBE630", channel="release", pre=None):
        r = {"platform": platform, "channel": channel, "product": "unifi-firmware",
             "version": f"v{major}.{minor}.{patch}+{build}", "version_major": major,
             "version_minor": minor, "version_patch": patch, "version_build": str(build)}
        if pre:
            r["version_prerelease"] = pre
        return r

    def test_version_order(self):
        from uhg.firmware import newer, valid_version
        self.assertTrue(newer("8.0.10.1", "8.0.9.99999"))       # numeric, not string order
        self.assertTrue(newer("8.1.0.20500", "8.0.4.19980"))
        self.assertTrue(newer("8.1.0.20500", "8.1.0-beta.1.20400"))   # release after its pre-release
        self.assertFalse(newer("8.0.4.19980", "8.0.4.19980"))
        for bad in ("v8.0.4+19980", "8.0.4", "8.0.4.1; rm -rf /", "", None, 8):
            self.assertFalse(valid_version(bad), bad)

    def test_default_until_something_is_known(self):
        self.assertEqual(self.fw.version(), "8.0.4.19980")
        self.assertEqual(self.fw.status()["source"], "default")

    def test_catalog_newer_release_is_adopted_and_persisted(self):
        from uhg.config import State
        self.catalog["_embedded"]["firmware"] = [
            self.rec(8, 1, 2, 20500), self.rec(9, 0, 0, 1, platform="UMBBE633"),
            self.rec(9, 9, 9, 9, channel="beta")]
        self.assertEqual(self.fw.check_now(), "8.1.2.20500")
        self.assertEqual(self.fw.version(), "8.1.2.20500")
        self.assertEqual(self.changes, ["8.1.2.20500"])
        q = self.requests[0]
        for f in ("eq~~product~~unifi-firmware", "eq~~channel~~release", "eq~~platform~~UMBBE630"):
            self.assertIn(f, q)
        # survives a restart
        self.fw.state = State(self.state.path)
        self.assertEqual(self.fw.version(), "8.1.2.20500")

    def test_catalog_older_or_same_changes_nothing(self):
        self.catalog["_embedded"]["firmware"] = [self.rec(7, 5, 3, 19533)]
        self.assertEqual(self.fw.check_now(), "7.5.3.19533")
        self.assertEqual(self.fw.version(), "8.0.4.19980")
        self.assertEqual(self.changes, [])

    def test_catalog_unreachable_keeps_last_known(self):
        self.state.update(firmware_version="8.1.2.20500", firmware_source="catalog")
        fw = self._tracker(url="http://127.0.0.1:1/api/firmware-newest")
        self.assertIsNone(fw.check_now())
        self.assertEqual(fw.version(), "8.1.2.20500")
        self.assertTrue(fw.status()["error"])

    def test_empty_catalog_is_an_error_not_a_downgrade(self):
        self.assertIsNone(self.fw.check_now())
        self.assertEqual(self.fw.version(), "8.0.4.19980")
        self.assertIn("no release firmware", self.fw.status()["error"])

    def test_controller_upgrade_request_wins(self):
        self.assertTrue(self.fw.accept_from_controller("8.2.0-rc.1.21000"))   # early access
        self.assertEqual(self.fw.version(), "8.2.0-rc.1.21000")
        self.catalog["_embedded"]["firmware"] = [self.rec(8, 1, 0, 20000)]   # older release
        self.fw.check_now()
        self.assertEqual(self.fw.version(), "8.2.0-rc.1.21000")
        self.assertFalse(self.fw.accept_from_controller("not-a-version"))
        self.assertEqual(self.fw.version(), "8.2.0-rc.1.21000")

    def test_newer_builtin_default_beats_stale_catalog_value(self):
        self.state.update(firmware_version="7.5.3.19533", firmware_source="catalog")
        self.assertEqual(self.fw.version(), "8.0.4.19980")

    def test_auto_off_reports_config_value_and_never_fetches(self):
        self.cfg.firmware_auto = False
        self.state.update(firmware_version="8.1.2.20500", firmware_source="catalog")
        self.assertEqual(self.fw.version(), "8.0.4.19980")
        self.assertIsNone(self.fw.check_now())
        self.assertEqual(self.requests, [])

    def test_agent_upgrade_reply_and_payload(self):
        from uhg.agent import InformAgent
        from uhg.config import Config
        from uhg.payload import PayloadBuilder

        class E:
            def status(self):
                return {"state": "STANDBY"}

        class Hs:
            def status(self):
                return {}

            def configured(self):
                return True

            def list(self):
                return []

        cfg = Config(device_mac="74:ac:b9:00:00:01", lan_iface="lo", wifi_iface="lo")
        self.fw.cfg = cfg
        pb = PayloadBuilder(cfg, E(), Hs(), self.fw)
        agent = InformAgent(cfg, self.state, pb, firmware=self.fw)
        self.assertEqual(agent.build_payload("http://x/inform")["version"], "8.0.4.19980")
        agent._handle_response({"_type": "upgrade", "version": "8.1.2.20500",
                                "url": "https://fw-download.example/x.bin"})
        self.assertEqual(agent.build_payload("http://x/inform")["version"], "8.1.2.20500")
        self.assertEqual(agent.interval, 1)


if __name__ == "__main__":
    unittest.main()
