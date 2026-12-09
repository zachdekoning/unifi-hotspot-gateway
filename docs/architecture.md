# Architecture

A technical reference for people who want to understand, debug or extend UniFi Hotspot
Gateway (`uhg`). It assumes basic Linux networking (routing tables, nftables, NAT). For the
plain-language version, read [how-it-works.md](how-it-works.md) first.

Confidence notes: behaviour marked **observed** was seen on real hardware (UDM Pro, UniFi
OS 6.0.19) or against a UniFi Network 10.6.x controller. Anything not marked that way is
simply how this code works.

1. [Components](#1-components)
2. [The inform protocol](#2-the-inform-protocol)
3. [Adoption](#3-adoption)
4. [What the gateway reports](#4-what-the-gateway-reports)
5. [What UniFi configures](#5-what-unifi-configures)
6. [Tunnel and routing](#6-tunnel-and-routing)
7. [Datapath modes (nftables)](#7-datapath-modes-nftables)
8. [Detecting failover and failback](#8-detecting-failover-and-failback)
9. [The state machine](#9-the-state-machine)
10. [Hotspot management](#10-hotspot-management)
11. [DNS](#11-dns)
12. [Web interface and API](#12-web-interface-and-api)
13. [Files, service and installer](#13-files-service-and-installer)
14. [Tests](#14-tests)

---

## 1. Components

```
                 ┌──────────────────────────── uhg (one Python process) ─────────────────────────────┐
 UniFi ◀─inform─▶│ agent.py ── payload.py            engine.py (state machine, 2 Hz tick)            │
 controller      │   │ system_cfg                      │        │            │                     │
                 │   ▼                                 ▼        ▼            ▼                     │
 UDM ══GRE══════▶│ datapath.py (gre1, ip rules, nft)   dnsprobe.py (:5399)   hotspot.py ── nmcli ──┼─▶ Wi-Fi
                 │ web.py + auth.py + ui.html (:8088)                                             │
                 └────────────────────────────────────────────────────────────────────────────────┘
```

| module | responsibility |
|---|---|
| `uhg/inform.py` | TNBU packet codec: header, AES-128-GCM/CBC, zlib/snappy |
| `uhg/agent.py` | Inform loop: controller discovery, adoption, applying `mgmt_cfg`/`system_cfg`, `setdefault` |
| `uhg/payload.py` | Builds the device status JSON (a U5G Max with an `mbb` block derived from the hotspot) |
| `uhg/firmware.py` | The firmware version to report: daily catalog check, versions requested by the controller ([§4.1](#41-firmware-version)) |
| `uhg/datapath.py` | GRE device, policy routing, nftables ruleset per mode, counters, the `recent_dst` set |
| `uhg/dnsprobe.py` | DNS server on the tunnel: synthetic answers in standby, forwarding when active; TCP acceptor |
| `uhg/engine.py` | STANDBY / ACTIVATING / ACTIVE / DRAINING / FAILED, demand detection, test mode |
| `uhg/hotspot.py` | NetworkManager profiles `uhg-N`, scan, join, leave, link status |
| `uhg/web.py`, `uhg/auth.py`, `uhg/ui.html` | HTTP API and single-page UI, authentication |
| `uhg/config.py` | `Config` (operator settings, `/etc/uhg/config.json`) and `State` (adoption, `/var/lib/uhg/state.json`) |
| `uhg/main.py` | Wires everything together; maintenance thread; CLI (`uhg status/url/reset-password/forget`) |
| `uhg/sysinfo.py` | Interface addresses, counters, CPU/memory for the inform payload |

Threads: inform loop, engine tick (every 0.5 s), maintenance (re-asserts GRE and rules
every 30 s), firmware check (daily), DNS server, TCP acceptor, HTTP server, and short-lived join/scan workers.

Dependencies: Python ≥ 3.9 standard library plus `cryptography`; system tools
`ip`, `nft`, `conntrack`, `nmcli`, `iw`. No shell is ever invoked: all commands are run as
argument lists.

## 2. The inform protocol

UniFi devices talk to the controller over HTTP: the device POSTs an encrypted status
message ("inform") to `http://<controller>:8080/inform`, and the reply carries
instructions. The device starts the exchange every time; the controller never connects
to the device.

**Packet** (`inform.py`), big-endian:

| offset | size | field |
|---|---|---|
| 0 | 4 | magic `TNBU` |
| 4 | 4 | packet version (0) |
| 8 | 6 | device MAC |
| 14 | 2 | flags: 1 = encrypted, 2 = zlib, 4 = snappy, 8 = AES-GCM |
| 16 | 16 | IV |
| 32 | 4 | data version (1) |
| 36 | 4 | payload length |
| 40 | n | payload |

**Encryption.** AES-128 with key = the 16 bytes of the device's hex `authkey`.

- GCM (used after adoption): the nonce is the **full 16-byte IV**, the 128-bit tag is
  appended, and the **40-byte header is authenticated** as AAD (with the length field
  covering ciphertext + tag).
- CBC (legacy): PKCS#7 padding, IV from the header.
- Before adoption, devices use the well-known default key `ba86f2bbe107c7c57eb5f2690775c712`.
- Compression (zlib) is applied before encryption.

**Replies** (observed): the controller answers GCM devices with flags `9`
(encrypted + GCM, uncompressed) and a fresh IV. HTTP **404** means "unknown device or not
adopted yet"; **400** means it could not decrypt the packet.

**Controller discovery** (`agent.py`): if `inform_url` is set in the config, only that URL
is used. Otherwise the agent tries, in order, the last URL that worked (stored in
`state.json`), `http://<IPv4 default gateway>:8080/inform`, then `http://unifi:8080/inform`.
On a UniFi gateway such as a UDM, the default gateway *is* the controller, so no
configuration is needed.

## 3. Adoption

Sequence (observed, identical on a UDM Pro and a standalone controller):

```
device → inform (default key)                    ← 404              device appears as "U5G Max", pending
user   → clicks Adopt
device → inform (default key)                    ← setparam{mgmt_cfg: authkey, cfgversion, use_aes_gcm=true, ...}
device → inform (new key, GCM)                   ← noop             (system_cfg is generated asynchronously)
device → inform …                                ← setparam{mgmt_cfg, system_cfg, cfgversion}
device → inform (reports that cfgversion)        ← noop{interval}   device "Online"
user   → Forget                                  ← setdefault       device returns to the default key
```

Implementation details that matter:

- **Echo `cfgversion`.** The device must report the last `cfgversion` it applied, or UniFi
  keeps it in "provisioning" and resends the config. The agent persists it in `state.json`.
- **`system_cfg` arrives late.** The reply after `mgmt_cfg` is usually a `noop`; the full
  config comes a few informs later. The agent reports status `connected` only once it has
  a `system_cfg`.
- **Key recovery.** A 404 while holding a key, or three 400s in a row, resets the agent to the
  default key and `pending`, so a controller reset or Forget never leaves it stuck.
- **Inform vs SSH adoption.** When you click Adopt, the controller decides whether the
  device was found "locally" or via an L3 inform. A device is treated as local, and
  adopted **over SSH** with default credentials, when its reported `ip`/`netmask` subnet
  contains the controller's address **and** the inform came from that IP (observed: SSH
  attempts as user `ubnt`, then a stall with "Connection Interrupted"). This gateway has no
  such login, so it reports `netmask: 255.255.255.255` (`report_host_netmask`). The subnet
  test then fails, the controller logs "discovered via L3 inform, skip SSH adoption", and
  the key arrives in the next inform reply. Nothing else uses that field.
- **Commands.** `upgrade` is never acted on as an upgrade (nothing is downloaded or
  flashed), but its `version` becomes the reported firmware ([§4.1](#41-firmware-version)).
  `cmd` is logged and ignored. `reboot` re-applies the datapath.

## 4. What the gateway reports

`payload.py` builds a normal UniFi device payload (`model: UMBBE630`, `version: 8.0.4.19980`,
interface and system statistics) plus an **`mbb` block**, the mobile-broadband status a
U5G reports:

```json
"mbb": {"mode": "failover", "state": "ready", "imei": "35…", "primary_slot": 1, "has_coverage": true,
  "radio": {"rat": "LTE", "band": "2.4GHz", "networkoperator": "Wi-Fi: Alex’s iPhone", "mcc_cc2": "US",
            "signal": -54, "signal_percent": 92, "rsrp": -84, "mcc": 0, "mnc": 0},
  "sim": [{"slot": 1, "card_present": true, "active": true, "iccid": "89…", "spn": "Alex’s iPhone",
           "rxbytes": 0, "txbytes": 0}],
  "ip_settings": {"ipv4_address": "172.20.10.3", "ipv4_netmask": "255.255.255.240", "mtu": 1428}}
```

- Each configured hotspot is reported as a "SIM slot", with a stable pseudo-ICCID derived
  from its SSID. The active one carries the Wi-Fi interface's byte counters.
- `state` mapping: engine ACTIVATING → `searching`; FAILED → `connecting`; otherwise `ready`
  when a hotspot is configured, else `sim_activation`.
- **Mandatory fields.** `radio.rat`, `radio.band`, `radio.networkoperator` and
  `radio.mcc_cc2` must be present strings. If one is missing, UniFi Network throws an
  exception while building the **site-wide** configuration, and provisioning stalls for
  *every* device on the site (observed on 10.6.x: `NullPointerException: mccCc2`).
  `sanitize_mbb()` guarantees them. Keep this in mind if you change the payload.

### 4.1 Firmware version

UniFi Network periodically compares each device's reported `version` with the newest
firmware it knows for that model, and sets `upgradable` (the "Update available" notice) when
they are **different**. It is a string comparison, not "older than": a device reporting a
higher, made-up version would be offered a downgrade. So the gateway reports exactly the
version UniFi considers newest. The controller formats catalog versions as
`major.minor.patch[-prerelease].build` (e.g. `8.0.4.19980`), and so does `firmware.py`.

Sources, most authoritative first:

1. **The controller's `upgrade` command.** Clicking *Update* sends
   `upgrade {version, url, md5sum}`. The gateway ignores the URL and reports `version` from
   the next inform on (about a second later), like a device that rebooted into it; UniFi
   shows the update as done and the device stays Online. This is the only way to learn
   Early Access / beta versions, which the controller fetches with the owner's UI account.
2. **Ubiquiti's public firmware catalog**, the service the controller itself polls:
   `GET https://fw-update.ui.com/api/firmware-newest?filter=eq~~product~~unifi-firmware&filter=eq~~channel~~release&filter=eq~~platform~~UMBBE630`.
   Checked 30 s after start and then every `firmware_check_hours`. A newer release replaces
   the reported version; an older or missing one changes nothing.
3. **`firmware_version`** from the config, the built-in default.

The chosen version is stored in `state.json` (`firmware_version`, `firmware_source`), so it
survives restarts and works without internet access. A catalog version never goes below a
newer built-in default; a controller-requested version is reported as-is, even if older (a
deliberate rollback). Versions from either source must match the expected format.

## 5. What UniFi configures

After adoption the controller pushes (in `system_cfg`, a `key=value` text blob) the usual
device sections plus:

```
mbb.mode=failover
mbb.gre.tunnel.ip=100.127.125.128
mbb.gre.tunnel.netmask=255.255.255.254
mbb.primary_slot=1
```

On its own side it creates a WAN network "UniFi 5G A": purpose WAN, interface `gre1`,
address `100.127.125.129/31` with gateway `.128` (the device), load-balancing type
**failover-only**, and linked to the device's MAC (observed). Forgetting the device removes it.

The tunnel subnet comes from a per-site pool: a site with other 5G devices gets the next
one (e.g. `gre5` with `100.127.125.136/31`). The agent always uses `mbb.gre.tunnel.ip` from
`system_cfg` and assumes the UDM is "tunnel IP + 1"; nothing is hard-coded to `.128`.

## 6. Tunnel and routing

**GRE** (`Datapath.ensure_gre`): keyless GRE, matching what the UDM builds (observed):

```
ip tunnel add gre1 mode gre remote <UDM LAN IP> local <our LAN IP> ttl 255
ip addr add 100.127.125.128/31 dev gre1
ip link set gre1 mtu 1476 up
```

The remote is the LAN interface's IPv4 default gateway (the UDM). `ensure_gre` is locked
and idempotent: it rebuilds the device only when the endpoints or addressing change, and
the maintenance thread calls it every 30 s to repair anything that disappeared.

**Policy routing** keeps the host's own networking on the LAN and confines tunnel traffic
to the hotspot:

| rule | meaning |
|---|---|
| `pref 1000 iif gre1 lookup 100` | traffic from the tunnel uses routing table 100 |
| `pref 1001 iif gre1 unreachable` | …and if table 100 has no route, it is rejected; it **never** falls through to the main table (your LAN/WAN1) |
| `pref 1002 from <hotspot IP> lookup 100` | traffic the host sends from its hotspot address (DNS forwarding) uses the hotspot |

Table 100 holds the route to the tunnel peer (`100.127.125.129/32 dev gre1`) and, only
while active, `default via <hotspot gateway> dev wlan0 onlink mtu lock <uplink MTU>`. NetworkManager is told to
put the hotspot's own routes into table 100 too (`ipv4.route-table 100`), so joining the
hotspot never changes the host's main default route.

**MTU.** UniFi sets 1476 on its end of the tunnel (1500 Ethernet − 20 outer IPv4 − 4 GRE),
and so does the gateway. The tunnel is usually not the narrowest link, though. The phone's
mobile connection behind `wlan0` often carries less (carrier MTUs around 1400–1440, minus
another 20 bytes when the phone translates IPv4 onto an IPv6-only network). Some mobile
networks also drop oversized packets without sending the ICMP "fragmentation needed"
message that path MTU discovery depends on. When that happens, small requests work but
large responses stall: pages load and their images don't.

The gateway can't see the phone's mobile MTU, so it works with an **uplink MTU**:

- `uplink_mtu` set to 1280–1500: that value is used.
- `uplink_mtu` = 0 (auto, the default): the gateway starts at 1280, which works on any IPv4
  path. Right after joining, `Datapath.probe_path_mtu` sends don't-fragment pings from the
  hotspot address to `probe_real_target` and binary-searches the largest size that gets
  through. A lost probe counts as "too big", so a network that silently drops large packets
  is measured correctly. The probe uses a temporary host route without the MTU lock, takes
  ≤ ~20 s, and runs in the background. If it can't measure anything (for example the target
  doesn't answer pings), the gateway stays at 1280.

The uplink MTU is applied in two places:

1. The TCP MSS of SYNs in both directions is clamped to `min(uplink MTU, 1476) − 40`, so
   TCP never sends a segment that is too large.
2. The hotspot default route gets `mtu lock <uplink MTU>`. Any other forwarded packet with
   DF set that is too large gets "fragmentation needed" **from this gateway**. Path MTU
   discovery then works even if the mobile network drops those messages.

The real U5G does the same with its modem's MTU (`min(wwan MTU, 1476) − 40`). The current
value and its source (detected / manual / safe default) are shown on the dashboard and
reported to UniFi in `ip_settings.mtu`.

## 7. Datapath modes (nftables)

All rules live in one table, `inet uhg`, replaced **atomically** (`nft -f -`) on each mode
change. After a change, conntrack entries from the tunnel peer are flushed so existing
flows pick up the new behaviour. The ruleset is generated by `Datapath.ruleset(mode)`.

Always present:

- `prerouting_count`: counts new connections arriving from `gre1`, and adds each
  destination address to the dynamic set **`recent_dst`** (15 s timeout). Ports in
  `ignore_ports` (53, 123) are excluded. This set is the input for demand detection.
- DNAT of DNS sent to the device's own tunnel address (`:53` → local `:5399`).
- `input`: the DNS (`5399`) and TCP acceptor (`9443`) ports only accept traffic from `gre1`;
  nothing new is accepted from the Wi-Fi interface.
- `forward`: `gre1 → wlan0` is accepted (and counted as `fwd_bytes`); everything else from
  `gre1` is rejected with host-unreachable; return traffic is allowed; the MSS is clamped to
  fit the uplink MTU (see §6).
- `postrouting`: masquerade out of the Wi-Fi interface.

| mode | extra rules | effect |
|---|---|---|
| **standby** | DNAT from `gre1`: ICMP echo → self; DNS to any address → `:5399`; TCP 80/443 → `:9443` | UniFi's pings, DNS and TCP-connect health checks are answered locally. Since no default route exists in table 100, nothing else gets out. |
| **active** | DNAT ICMP to `probe_answer_ipv4` → `probe_real_target` | Everything is forwarded through the hotspot. The UDM may still ping the synthetic address it cached from a standby DNS answer; those pings are redirected to a real target (default `1.1.1.1`), so UniFi measures the real path. |
| **failed** | none | No answers and no route: health checks fail, and UniFi marks the backup WAN down. |

## 8. Detecting failover and failback

The hard part: after failover, client traffic is NATed by the UDM to `100.127.125.129`,
the same source as UniFi's health checks (observed), so the source can't be used. The
difference is the **destinations**.

**Health checks observed on a UDM Pro**, all through the tunnel:

1. TCP SYNs to `13.224.181.{11,64,76,82}:443`, bursts of 3–4 every ~30 s;
2. `A? ping.ui.com` sent to the device (`100.127.125.128:53`) every 2–8 s;
3. ICMP echo every 3 s to the address that resolved to.

**Demand** (`Engine._demand`), computed every tick:

- `prefixes`: distinct destination **/24s** in `recent_dst` (last 15 s), minus known
  health-check prefixes (the configured `probe_prefixes`, seeded with `13.224.181`, plus
  learned ones);
- `names`: distinct DNS names, other than `probe_domains`, asked of the DNS server within
  `trigger_window_s` (10 s).

**Trigger:** `prefixes ≥ trigger_prefixes (3)` **or** `names ≥ trigger_names (3)`. A real
failover easily exceeds this. The observed trigger was "7 new destination networks"
within the first second.

**Learning health-check targets.** In STANDBY and FAILED only (when nothing but the UDM's
own traffic flows), a /24 that **reappears at least twice, ≥ 20 s apart** is learned as a
probe target and ignored from then on. The history is cleared on every state change.
Learning during ACTIVE was a real bug: it learned hundreds of client /24s as "probes"
right after a failback.

**Failback.** While ACTIVE, any demand refreshes `last_activity`. Once there has been no
demand for `idle_timeout_s` (default 60 s), the engine goes to DRAINING. Byte counters are
deliberately ignored: servers keep sending FIN/RST retransmits to the old NAT address for
minutes after failback (observed), and these must not count as activity.

## 9. The state machine

```
                 trigger (client demand)             joined
   ┌─────────┐ ────────────────────────▶ ┌────────────┐ ───────▶ ┌────────┐
   │ STANDBY │                           │ ACTIVATING │          │ ACTIVE │◀──┐
   └─────────┘ ◀──────┐                  └────────────┘ ◀─────── └────────┘   │ traffic
        ▲              │ drained            │   no hotspot      link lost  │ idle   │ resumed
        │              └──────────── ┌──────────┐ ◀──────────────────────┘ │
        │ hold over (300 s)          │ DRAINING │ ─────────────────────────┘
        │                            └──────────┘
   ┌────────┐ ◀── no hotspot within abort_after_s (120 s), or none configured
   │ FAILED │ ── configured hotspot seen by a background scan ──▶ ACTIVATING
   └────────┘
```

| state | datapath | behaviour |
|---|---|---|
| STANDBY | standby | Answer health checks; watch demand; learn probe prefixes |
| ACTIVATING | standby | Join attempts (each ≤ `join_timeout_s`), retried until `abort_after_s` |
| ACTIVE | active | Forward through the hotspot; DNS forwarding; leave after `idle_timeout_s` of no demand (not while a test is running) |
| DRAINING | active | `drain_s` (20 s) grace; back to ACTIVE if demand returns; then disconnect → STANDBY |
| FAILED | failed | Honest "down". Scan every 60 s; a visible configured hotspot → ACTIVATING; after 300 s → STANDBY (spoof again) |

With no enabled hotspot configured, the engine goes straight to FAILED ("no hotspots
configured") and returns to STANDBY as soon as one is added.

**Test mode** (`POST /api/test`, the *Test Failover* button) forces ACTIVATING and keeps
ACTIVE for the requested time (60–3600 s) regardless of demand. *End Test* clears the force
flag, after which the normal idle rule applies.

## 10. Hotspot management

`hotspot.py` drives NetworkManager through `nmcli`. Each configured hotspot becomes a
profile `uhg-<index>` with:

| setting | why |
|---|---|
| `connection.autoconnect no` | only the engine decides when to join |
| `connection.interface-name <wifi_iface>` | bound to the hotspot adapter |
| `ipv4.route-table 100`, `ipv4.route-metric 50` | the hotspot's routes go to the policy table, never the main table |
| `ipv4.ignore-auto-dns yes` | the host keeps its own resolvers |
| `ipv6.method disabled` | IPv4-only backup |
| `802-11-wireless.hidden yes` | send directed probe requests: wakes iOS hotspots that aren't beaconing |
| `wifi-sec.key-mgmt wpa-psk`, `wifi-sec.psk` | WPA2/WPA3-Personal (omitted for open networks) |

**Joining** (`HotspotManager.connect`): enabled hotspots sorted by priority, the ones seen
in a fresh scan first; `nmcli --wait <join_timeout_s> con up uhg-N`. On "could not be
found", it rescans once and retries (iOS hotspots often appear only after being probed).

**Link status**: `nmcli dev show` for the address, plus the DHCP lease options for gateway
and DNS servers. Option names are matched exactly; an iPhone lease contains
`requested_routers = 1` before `routers = …`, and a loose match once produced
`default via 1.0.0.0`. Values from the hotspot's DHCP server are validated as IPv4 before
they are used in any command. `iw dev <if> link` provides signal and band. Non-ASCII SSIDs
(`\xe2\x80\x99` escapes in `iw` output) are decoded.

The installer disables autoconnect on other Wi-Fi profiles bound to the adapter, because
they would occupy the radio. Uninstall restores them.

## 11. DNS

The UDM uses the device as the DNS server for this WAN (observed), as a real U5G runs a DNS
forwarder on its tunnel interface. `ProbeDNS` (UDP and TCP on `:5399`, reached via DNAT):

| mode | behaviour |
|---|---|
| standby / failed | Names under `probe_domains` (`ui.com`, …) → `A probe_answer_ipv4` (203.0.113.10, a documentation address) with TTL 5 s; AAAA → no data. Other names → SERVFAIL, and the name counts towards `names` demand. |
| active | Everything is forwarded to the hotspot's DNS servers (from the DHCP lease), sent from the hotspot address so it routes via table 100. |

The short TTL limits how long the UDM pings the synthetic address after activation; the
active-mode ICMP redirect covers the rest.

`TcpAcceptor` (`:9443`) accepts and immediately closes connections, which is all a
TCP-connect health check needs.

## 12. Web interface and API

`web.py` serves `ui.html` (a single page, no external resources) and a JSON API on
`web_listen:web_port` (`0.0.0.0:8088`).

| method | path | purpose |
|---|---|---|
| GET | `/api/session` | `{password_set, authenticated, local, min_password_len}` (always open) |
| POST | `/api/setup` | set the first password (local network only; once) |
| POST | `/api/login`, `/api/logout` | session cookie |
| POST | `/api/password` | change the password (`current`, `new`); logs out other sessions |
| GET | `/api/status` | engine, adoption, tunnel, hotspot link, counters, host |
| GET/POST | `/api/hotspots` | list (passwords never returned) / replace the list; `psk: null` keeps the stored one |
| POST | `/api/scan` | nearby networks |
| GET/POST | `/api/settings` | `idle_timeout_s` (30–3600) and `uplink_mtu` (0 = auto, or 1280–1500), applied live; send either or both |
| POST | `/api/test`, `/api/test/cancel` | start (`seconds` 60–3600) / end test mode |

**Access model** (`auth.py`):

- No password set: open to local-network clients (loopback, RFC 1918, ULA, link-local), but
  never to `100.64.0.0/10` (the tunnel) or the hotspot's subnet.
- Password set: session cookie (`HttpOnly`, `SameSite=Strict`, 30 days, in memory, so a
  restart signs everyone out) or HTTP Basic with any user name. Loopback may always
  `GET /api/status`.
- The password is stored as PBKDF2-SHA256 (200,000 iterations). Five failures per client
  (form or Basic) lock it out for 60 s, doubling up to 15 min.
- Cookie-authenticated POSTs must be `application/json` (CSRF). `Host` must be an IP,
  single-label name, local suffix or `web_allowed_hosts` entry (DNS rebinding).
- Inputs are strictly typed and bounded; see [SECURITY.md](../SECURITY.md). The page is
  served with a per-response CSP nonce and contains no inline event handlers.

## 13. Files, service and installer

| path | content |
|---|---|
| `/opt/uhg/uhg/` | the code (replaced on every install) |
| `/etc/uhg/config.json` | operator settings, hotspots (with passwords), web password hash; mode 0600 |
| `/var/lib/uhg/state.json` | adoption state: authkey, cfgversion, last pushed configs; mode 0600 |
| `/var/lib/uhg/installed-by-uhg` | what the installer changed, for uninstall |
| `/etc/systemd/system/uhg.service` | `python3 -m uhg run`, `Restart=always`, after NetworkManager and nftables |
| `/usr/local/sbin/uhg` | admin command |
| `/etc/modules-load.d/uhg.conf` | loads `ip_gre` at boot |
| `/etc/NetworkManager/conf.d/90-uhg.conf` | only if NetworkManager wasn't already managing the host: limits it to the Wi-Fi adapter |

The device identity is the LAN adapter's MAC address. Moving to another host means a new
device in UniFi: Forget the old one first.

`install.sh` is idempotent: it installs missing packages (`python3 python3-cryptography
network-manager nftables iproute2 iw conntrack`), loads `ip_gre`, detects the LAN (IPv4
default route) and Wi-Fi (`iw dev`) interfaces (override with `UHG_LAN`/`UHG_WIFI`), writes
the files above, migrates older configs, starts the service and prints the next steps.
`--no-start`, `--keep-wifi-autoconnect` and `--uninstall` are available.

Config migrations happen in `Config.load` (`config_version`): v1 → v2 changed the old 300 s
idle default to 60 s; v2 → v3 replaced the plain-text web password with a hash.

## 14. Tests

| suite | runs where | covers |
|---|---|---|
| `tests/test_units.py` | anywhere (`python3 -m unittest tests.test_units`) | inform codec, DNS, DHCP/iw parsing, payload, firmware version tracking, path MTU probing and clamping, auth, config migration, the full HTTP setup/login/CSRF flow, malformed input, IP validation |
| `tests/netns_e2e.sh` | Linux as root | the real datapath and engine in network namespaces: a simulated UDM replays the observed health checks, then a failover over a hotspot path that black-holes packets over 1400 bytes, then failback (27 checks). A veth named `gre1` stands in for GRE, so `ip_gre` isn't needed |
| `tests/ui_xss/run.sh` | node + Playwright | loads every page with hostile values in every field; fails if anything executes |
| `tests/it_controller_adoption.py` | against a **test** controller you run | adoption, `system_cfg`, the "UniFi 5G A" network, Forget. Never point it at production |
| `tests/it_firmware_update.py` | against a **test** controller, with internet access | an older reported firmware is flagged upgradable; the catalog check clears it; *Update* (`upgrade`) is absorbed and the device stays Online |
| `tests/probe_inform.py` | ad hoc | send one inform and print the decoded reply |

See [CONTRIBUTING.md](../CONTRIBUTING.md) for how to run them.
