"""Keeps the reported firmware version equal to the one UniFi Network thinks is newest.

Why: UniFi Network marks a device "upgradable" (and shows "Update available") whenever the
version it reports is *different* from the newest version the controller knows for that
model. It is an inequality test, not "older than": reporting a made-up higher version would
just turn the notice into an offer to downgrade. So the gateway has to report exactly the
version the controller considers newest, and follow it when Ubiquiti publishes a new one.

Two sources, in this order of authority:

1. The controller itself. When someone clicks "Update" in UniFi Network, the controller sends
   `upgrade {version: ...}` in an inform reply. We never flash anything, but from then on we
   report that version, as a real device would after rebooting into it. This also covers
   Early Access / beta firmware, which the public catalog does not list.
2. Ubiquiti's public firmware catalog (the same service the controller polls), checked once a
   day. A newer release-channel version for our model replaces the reported one, so the
   notice never appears for normal releases.

The last known version is kept in state.json, so it survives restarts and works offline.
`firmware_version` in config.json is the built-in default (used until something newer is
known); with `firmware_auto: false` that value is reported as-is and nothing is fetched.
"""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable

from . import __version__

log = logging.getLogger("uhg.firmware")

CATALOG_URL = "https://fw-update.ui.com/api/firmware-newest"

# Version as UniFi Network writes it for devices: major.minor.patch[-prerelease].build,
# e.g. 8.0.4.19980. Anything else (from the network or the controller) is refused.
VERSION_RE = re.compile(r"^(\d{1,4})\.(\d{1,4})\.(\d{1,5})(?:-([0-9A-Za-z.]{1,32}))?\.(\d{1,10})$")


def valid_version(v) -> bool:
    return isinstance(v, str) and bool(VERSION_RE.match(v))


def version_key(v: str) -> tuple:
    """Sort key: numeric parts compared as numbers; a pre-release sorts before its release."""
    m = VERSION_RE.match(v)
    if not m:
        raise ValueError(f"not a firmware version: {v!r}")
    major, minor, patch, pre, build = m.groups()
    return (int(major), int(minor), int(patch), pre is None, pre or "", int(build))


def newer(a: str, b: str) -> bool:
    """True if version a is newer than version b."""
    return version_key(a) > version_key(b)


def catalog_version(record: dict) -> str:
    """Format a catalog record the way the controller does: major.minor.patch[-pre].build."""
    s = f"{record['version_major']}.{record['version_minor']}.{record['version_patch']}"
    if record.get("version_prerelease"):
        s += f"-{record['version_prerelease']}"
    return f"{s}.{record['version_build']}"


class FirmwareTracker:
    def __init__(self, cfg, state, catalog_url: str = CATALOG_URL,
                 on_change: Callable[[str], None] = lambda v: None):
        self.cfg = cfg
        self.state = state
        self.catalog_url = catalog_url
        self.on_change = on_change
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ queries
    def version(self) -> str:
        """The version to report in informs."""
        default = self.cfg.firmware_version
        if not getattr(self.cfg, "firmware_auto", True):
            return default
        stored = self.state.get("firmware_version")
        if not valid_version(stored):
            return default
        # What the controller asked for is reported as-is (it may be a deliberate rollback);
        # a catalog version never goes below a newer built-in default.
        if self.state.get("firmware_source") == "controller" or not valid_version(default):
            return stored
        return stored if newer(stored, default) else default

    def status(self) -> dict:
        return {
            "version": self.version(),
            "auto": getattr(self.cfg, "firmware_auto", True),
            "source": self.state.get("firmware_source") or "default",
            "latest_catalog": self.state.get("firmware_catalog_version", ""),
            "checked_at": self.state.get("firmware_checked_at", 0),
            "error": self.state.get("firmware_check_error", ""),
        }

    # ------------------------------------------------------------------ updates
    def accept_from_controller(self, version) -> bool:
        """Controller sent `upgrade {version}`: report that version from now on."""
        if not valid_version(version):
            log.warning("ignoring upgrade request with unexpected version %r", version)
            return False
        return self._set(version, "controller")

    def check_now(self) -> str | None:
        """Ask the catalog for the newest release for our model. Returns the version or None."""
        if not getattr(self.cfg, "firmware_auto", True):
            return None
        try:
            latest = self.fetch_latest()
        except Exception as e:  # network down, catalog changed, ...: keep the last known version
            log.warning("firmware catalog check failed: %s", e)
            self.state.update(firmware_checked_at=int(time.time()), firmware_check_error=str(e)[:200])
            return None
        self.state.update(firmware_checked_at=int(time.time()), firmware_check_error="",
                          firmware_catalog_version=latest)
        current = self.version()
        if newer(latest, current):
            log.info("newer firmware for %s in the catalog: %s (was reporting %s)", self.cfg.model, latest, current)
            self._set(latest, "catalog")
        else:
            log.info("firmware catalog: newest %s is %s; reporting %s", self.cfg.model, latest, current)
        return latest

    def fetch_latest(self) -> str:
        q = urllib.parse.urlencode([("filter", "eq~~product~~unifi-firmware"),
                                    ("filter", "eq~~channel~~release"),
                                    ("filter", f"eq~~platform~~{self.cfg.model}")])
        req = urllib.request.Request(f"{self.catalog_url}?{q}", headers={
            "Accept": "application/json", "User-Agent": f"uhg/{__version__}"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read(1 << 20))
        best = None
        for rec in data.get("_embedded", {}).get("firmware", []):
            if rec.get("platform") != self.cfg.model or rec.get("channel", "release") != "release":
                continue
            try:
                v = catalog_version(rec)
            except KeyError:
                continue
            if valid_version(v) and (best is None or newer(v, best)):
                best = v
        if best is None:
            raise ValueError(f"no release firmware listed for {self.cfg.model}")
        return best

    def _set(self, version: str, source: str) -> bool:
        with self._lock:
            before = self.version()
            self.state.update(firmware_version=version, firmware_source=source)
            after = self.version()
        if after != before:
            log.info("now reporting firmware %s (from %s)", after, source)
            self.on_change(after)
            return True
        return False

    # ------------------------------------------------------------------ thread
    def run(self, first_delay_s: float = 30.0) -> None:
        delay = first_delay_s
        while not self._stop.is_set():
            self._wake.wait(delay)
            self._wake.clear()
            if self._stop.is_set():
                break
            ok = self.check_now() is not None
            hours = max(1, int(getattr(self.cfg, "firmware_check_hours", 24)))
            # +-10% jitter so many gateways don't all ask at the same moment; retry sooner on errors
            delay = hours * 3600 * random.uniform(0.9, 1.1) if ok else 3600

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
