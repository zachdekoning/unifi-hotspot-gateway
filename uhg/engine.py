"""On-demand failover state machine.

  STANDBY ──client demand──▶ ACTIVATING ──joined──▶ ACTIVE ──idle──▶ DRAINING ──▶ STANDBY
                                 │                    │ link lost
                                 ▼ give up            ▼
                               FAILED ◀─────────── ACTIVATING
                                 │ retry/cooldown
                                 ▼
                              STANDBY

STANDBY/ACTIVATING/DRAINING: probes from the UDM are answered locally (WAN looks healthy).
ACTIVE: everything (incl. probes) is forwarded through the hotspot -> UniFi sees real health.
FAILED: no spoofing and no uplink -> UniFi sees the WAN as down (honest).
"""
from __future__ import annotations

import collections
import logging
import threading
import time

from .datapath import SAFE_MTU

log = logging.getLogger("uhg.engine")

TICK = 0.5
FAILED_RETRY_S = 60
FAILED_HOLD_S = 300


class Engine:
    def __init__(self, cfg, datapath, hotspots, dns=None, clock=time.monotonic):
        self.cfg = cfg
        self.dp = datapath
        self.hs = hotspots
        self.dns = dns
        self.clock = clock
        self.state = "STANDBY"
        self.since = clock()
        self.reason = "startup"
        self.events = collections.deque(maxlen=50)
        self._win = collections.deque()          # (t, new_flows)
        self._last_counts = None
        self._last_activity = clock()
        self._activation_started = 0.0
        self._join_thread = None
        self._join_result = None
        self.force_until = 0.0
        self.last_ssid = ""
        self.activations = 0
        self.last_failover = None
        self._scan_hit = False
        self._present = set()
        self._appear = {}
        self.probe_prefixes = set()
        self.last_demand = {}
        self._scanning = False
        self._last_scan = 0.0
        self._uplink_gen = 0          # bumps on every join/leave: stale MTU probes are discarded
        self.mtu_source = "safe default"
        self._stop = threading.Event()
        self._lock = threading.RLock()

    # ------------------------------------------------------------ public api
    def status(self) -> dict:
        with self._lock:
            return {"state": self.state, "since": self.since, "reason": self.reason,
                    "last_ssid": self.last_ssid, "activations": self.activations,
                    "last_failover": self.last_failover,
                    "demand": self.last_demand,
                    "learned_probe_prefixes": sorted(p + ".0/24" for p in self.probe_prefixes),
                    "forced": self.force_until > self.clock(),
                    "uplink_mtu": self.dp.uplink_mtu, "uplink_mtu_source": self.mtu_source,
                    "events": list(self.events)[-15:]}

    def force_active(self, seconds: int) -> None:
        with self._lock:
            self.force_until = self.clock() + seconds
            if self.state in ("STANDBY", "FAILED", "DRAINING"):
                self._go("ACTIVATING", f"manual test for {seconds}s")

    def cancel_force(self) -> None:
        with self._lock:
            self.force_until = 0.0

    def mtu_setting_changed(self) -> None:
        """Apply a new uplink_mtu setting at once if the hotspot is in use."""
        with self._lock:
            if self.state in ("ACTIVE", "DRAINING"):
                self._start_mtu(self.cfg.uplink_mtu)

    def _start_mtu(self, setting: int) -> None:
        """Fixed setting: use it. Auto: safe value now, measured value once the probe is done."""
        self._uplink_gen += 1
        if setting:
            self.mtu_source = "manual"
            self.dp.set_uplink_mtu(setting)
            return
        self.mtu_source = "detecting"
        self.dp.set_uplink_mtu(SAFE_MTU)
        threading.Thread(target=self._probe_mtu, args=(self._uplink_gen,), daemon=True, name="mtu").start()

    def _probe_mtu(self, gen: int) -> None:
        try:
            mtu = self.dp.probe_path_mtu(self.cfg.probe_real_target)
        except Exception:
            log.exception("path MTU probe failed")
            mtu = None
        with self._lock:
            if gen != self._uplink_gen or self.cfg.uplink_mtu:
                return                                  # left/rejoined/setting changed meanwhile
            if mtu:
                self.mtu_source = "detected"
                self.dp.set_uplink_mtu(mtu)
                log.info("detected hotspot path MTU %d", mtu)
            else:
                self.mtu_source = "safe default (could not measure)"
                log.warning("could not measure the hotspot path MTU; keeping %d", self.dp.uplink_mtu)

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        self.dp.apply("standby")
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("engine tick failed")
            time.sleep(TICK)

    # -------------------------------------------------------------- internals
    def _go(self, new: str, reason: str) -> None:
        if new == self.state:
            return
        log.info("%s -> %s (%s)", self.state, new, reason)
        self.events.append({"t": time.time(), "from": self.state, "to": new, "reason": reason})
        self.state, self.since, self.reason = new, self.clock(), reason
        self._appear.clear()          # appearances only count within one idle period

    def _demand(self, now: float) -> tuple[int, int, set]:
        """How much *client* demand is arriving through the tunnel right now.

        Observed on a real UDM Pro: in normal operation the gateway itself sends
        health checks through this WAN — TCP SYNs to a handful of CDN addresses
        (one /24) every ~30 s, plus DNS for ping.ui.com — all from the same NAT
        address clients use after failover. So we cannot filter by source; instead:
          * destinations: distinct /24s seen in the kernel's recent_dst set (last 15 s),
            minus /24s learned as periodic probe targets while in STANDBY;
          * names: distinct non-probe DNS names asked of us within the window.
        """
        prefixes = {ip.rsplit(".", 1)[0] for ip in self.dp.recent_destinations()}
        # Only gateway self-traffic flows while idle (STANDBY/FAILED), so only learn there.
        # Recording appearances in every state learned ~280 *client* /24s as "health checks"
        # the moment a real failover ended (found on hardware); _go() resets the history.
        if self.state in ("STANDBY", "FAILED"):
            for p in prefixes - self._present:        # (re)appearance of a prefix
                self._appear.setdefault(p, collections.deque(maxlen=8)).append(now)
        self._present = prefixes
        if self.state in ("STANDBY", "FAILED"):   # only gateway self-traffic flows then
            for p, ts in self._appear.items():
                if p not in self.probe_prefixes and len(ts) >= 2 and ts[-1] - ts[0] >= 20:
                    self.probe_prefixes.add(p)
                    log.info("learned UniFi health-check target %s.0/24", p)
        nonprobe = prefixes - self.probe_prefixes - set(self.cfg.probe_prefixes)
        names = self.dns.distinct_other_since(now - self.cfg.trigger_window_s) if self.dns else 0
        return len(nonprobe), names, nonprobe

    def tick(self) -> None:
        with self._lock:
            now = self.clock()
            n_dst, n_names, nonprobe = self._demand(now)
            self.last_demand = {"prefixes": n_dst, "names": n_names}
            if n_dst or n_names:
                self._last_activity = now
            trigger = n_dst >= self.cfg.trigger_prefixes or n_names >= self.cfg.trigger_names
            why = f"client demand: {n_dst} new destination networks, {n_names} DNS names"
            self._win.clear()
            if trigger:
                self._win.append((now, n_dst + n_names))
            forced = self.force_until > now
            st = self.state
            configured = self.hs.configured()

            # Never claim to be a healthy backup when there is nothing to fail over to.
            if not configured and st in ("STANDBY", "ACTIVATING", "DRAINING"):
                self._join_thread = None
                self._activation_started = 0.0
                self._deactivate(apply_mode="failed")
                self._go("FAILED", "no hotspots configured")
                return
            if configured and st == "FAILED" and self.reason == "no hotspots configured":
                self.dp.apply("standby")
                self._go("STANDBY", "hotspot configured")
                return

            if st == "STANDBY":
                if trigger:
                    self._go("ACTIVATING", why)
            elif st == "ACTIVATING":
                self._drive_join(now)
            elif st == "ACTIVE":
                hs = self.hs.status()
                if not hs.get("connected"):
                    self._go("ACTIVATING", "hotspot link lost")
                elif not forced and now - self._last_activity > self.cfg.idle_timeout_s:
                    self._go("DRAINING", f"no client flows for {self.cfg.idle_timeout_s}s (UniFi failed back)")
            elif st == "DRAINING":
                if trigger:
                    self._go("ACTIVE", "traffic resumed")
                elif now - self.since > self.cfg.drain_s:
                    self._deactivate()
                    self._go("STANDBY", "drained")
            elif st == "FAILED":
                if self._scan_hit:
                    self._scan_hit = False
                    self._go("ACTIVATING", "configured hotspot became visible")
                elif now - self.since > FAILED_HOLD_S:
                    self.dp.apply("standby")
                    self._go("STANDBY", "retry window over; spoofing health again")
                elif now - self._last_scan > FAILED_RETRY_S and not self._scanning:
                    self._last_scan = now
                    self._scanning = True
                    threading.Thread(target=self._bg_scan, daemon=True, name="scan").start()

    def _drive_join(self, now: float) -> None:
        if self._join_thread is None:
            if self._activation_started == 0.0:
                self._activation_started = now
            self._join_result = None
            self._join_thread = threading.Thread(target=self._join, daemon=True, name="join")
            self._join_thread.start()
            return
        if self._join_thread.is_alive():
            return
        self._join_thread = None
        if self._join_result:
            hs = self.hs.status()
            self.dp.set_uplink(hs.get("ip"), hs.get("gateway"))
            self.dp.apply("active")
            self._start_mtu(self.cfg.uplink_mtu)
            if self.dns:
                self.dns.set_upstream(hs.get("dns") or [hs.get("gateway")], hs.get("ip"))
            self.last_ssid = hs.get("ssid", "")
            self.activations += 1
            self.last_failover = time.time()
            self._activation_started = 0.0
            self._last_activity = now
            self._go("ACTIVE", f"joined {self.last_ssid!r}")
            return
        if now - self._activation_started > self.cfg.abort_after_s:
            self._activation_started = 0.0
            self._deactivate(apply_mode="failed")
            self._go("FAILED", f"no hotspot within {self.cfg.abort_after_s}s: {self.hs.last_error}")
        # else: loop starts another join attempt next tick

    def _bg_scan(self) -> None:
        try:
            visible = {n["ssid"] for n in self.hs.scan()}
            self._scan_hit = any(h.enabled and h.ssid in visible for h in self.hs.list())
        except Exception:
            log.exception("scan error")
        finally:
            self._scanning = False

    def _join(self) -> None:
        try:
            self._join_result = self.hs.connect()
        except Exception as e:
            log.exception("join error")
            self.hs.last_error = str(e)
            self._join_result = False

    def _deactivate(self, apply_mode: str = "standby") -> None:
        self._uplink_gen += 1
        if self.dns:
            self.dns.set_upstream(None, None)
        try:
            self.hs.disconnect()
        finally:
            self.dp.set_uplink(None, None)
            self.dp.apply(apply_mode)
