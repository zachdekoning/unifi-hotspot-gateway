# Configuration

Most people never need this page: the installer writes a working configuration, and
hotspots, the disconnect delay and the password are managed in the web interface.

Everything lives in **`/etc/uhg/config.json`** (root-only, mode 0600, because it holds hotspot
passwords). After editing it by hand, restart the service:

```bash
sudo systemctl restart uhg
```

Keys you leave out take their default values. Unknown keys are ignored.

## Interfaces and identity

| key | default | description |
|---|---|---|
| `lan_iface` | detected | Wired interface on the UniFi LAN. The GRE tunnel runs over it, and its MAC is the device's identity in UniFi. Set by the installer (`UHG_LAN=` to override) |
| `wifi_iface` | detected | Wi-Fi interface used to join hotspots (`UHG_WIFI=` to override) |
| `device_mac` | `""` | Override the MAC reported to UniFi. Empty = MAC of `lan_iface`. In a container, set it with `UHG_MAC=` ([details](container.md#a-mac-address-of-its-own)) |
| `hostname` | `"U5G-Max"` | Hostname reported to UniFi |
| `country` | `"US"` | ISO 3166 country code reported as the "radio" country |
| `model`, `model_display` | `UMBBE630`, `U5G Max` | The emulated device. Don't change these unless you know UniFi supports the alternative |
| `firmware_version` | `8.0.4.19980` | Built-in default firmware version. Reported until a newer one is known (see below) |
| `firmware_auto` | `true` | Keep the reported firmware equal to the newest UniFi knows, so UniFi doesn't show "Update available": a daily check of Ubiquiti's firmware catalog, plus whatever version UniFi asks for when someone clicks *Update* (nothing is ever flashed). `false` = always report `firmware_version` and never contact the catalog |
| `firmware_check_hours` | `24` | How often to check the catalog (±10 %; after a failed check, again in an hour) |
| `report_host_netmask` | `true` | Report a /32 netmask so UniFi adopts over the inform protocol instead of trying SSH. See [architecture §3](architecture.md#3-adoption) |
| `inform_url` | `""` | Force a controller URL, e.g. `http://192.168.1.1:8080/inform`. Empty = automatic (the IPv4 default gateway, then `unifi`) |

## Failover behaviour

| key | default | description |
|---|---|---|
| `idle_timeout_s` | `60` | **Disconnect delay**: after failback, leave the hotspot once no client traffic has arrived for this long. 30–3600. Also editable in *Settings* |
| `uplink_mtu` | `0` | **Hotspot MTU**: the largest packet the phone's mobile connection carries. `0` = auto-detect each time the hotspot is joined (starts at 1280, then measures). `1280`–`1500` = fixed. Lower it (1280 always works) if some sites stall or images don't load over the hotspot. Also editable in *Settings*. See [architecture §6](architecture.md#6-tunnel-and-routing) |
| `drain_s` | `20` | Extra grace before disconnecting, for open connections to finish |
| `join_timeout_s` | `30` | Time allowed for one hotspot join attempt |
| `abort_after_s` | `120` | If no hotspot can be joined within this time of a failover, report the backup WAN as down (FAILED) |
| `trigger_prefixes` | `3` | Failover is detected when this many distinct destination /24 networks appear in the tunnel within 15 s … |
| `trigger_names` | `3` | … or this many distinct DNS names are asked of the device within `trigger_window_s` |
| `trigger_window_s` | `10` | Window for `trigger_names` |
| `ignore_ports` | `[53, 123]` | Destination ports that never count as client demand (DNS, NTP) |
| `probe_prefixes` | `["13.224.181"]` | Known UniFi health-check destination /24s, never counted as demand. More are learned automatically and shown in *Settings → Device* |
| `probe_domains` | `["ui.com", "ping.ui.com", "www.ui.com"]` | DNS names UniFi uses for health checks; answered locally in standby |
| `probe_answer_ipv4` | `"203.0.113.10"` | Address returned for `probe_domains` in standby (a documentation address) |
| `probe_real_target` | `"1.1.1.1"` | While active, pings to `probe_answer_ipv4` are redirected here so UniFi measures the real link |

Lowering the trigger thresholds makes detection faster but risks false triggers from
UniFi's own traffic. Raising them makes detection more conservative. The defaults
detected a real failover within the first second.

## Hotspots

Managed on the *Hotspots* page. Stored as:

```json
"hotspots": [
  {"ssid": "Alex’s iPhone", "psk": "…", "priority": 20, "enabled": true},
  {"ssid": "Travel Router", "psk": "", "priority": 5, "enabled": false}
]
```

`psk` empty = open network. Higher `priority` is tried first. Each entry becomes a
NetworkManager profile `uhg-<n>` (see [architecture §10](architecture.md#10-hotspot-management)).

## Tunnel

Normally set by UniFi on adoption; these are only fallbacks.

| key | default | description |
|---|---|---|
| `gre_iface` | `"gre1"` | Name of the local GRE interface |
| `gre_local_ip`, `gre_netmask` | `100.127.125.128`, `255.255.255.254` | Tunnel address until UniFi provides one |
| `route_table` | `100` | Policy routing table for tunnel traffic and the hotspot's routes |

## Web interface

| key | default | description |
|---|---|---|
| `web_listen` | `"0.0.0.0"` | Listen address. Use the LAN IP to listen on one interface only |
| `web_port` | `8088` | Port |
| `web_password_hash` | `""` | PBKDF2 hash of the web password, managed by the UI. Empty = first-run setup mode. `sudo uhg reset-password` clears it |
| `web_allowed_hosts` | `[]` | Extra host names (FQDNs) you use to reach the UI, e.g. `["gateway.example.com"]`. IP addresses, single-label names and `.local`/`.lan`/`.home.arpa`/`.internal` names always work |

## Files written by uhg

| path | content |
|---|---|
| `/etc/uhg/config.json` | this configuration |
| `/var/lib/uhg/state.json` | adoption state (encryption key, config version). Delete it, or run `sudo uhg forget`, to re-adopt from scratch |

`config_version` records the config format; older files are migrated automatically on
start (and by the installer).
