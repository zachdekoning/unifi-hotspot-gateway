# UniFi Hotspot Gateway

**Use your phone's hotspot as a native UniFi backup WAN — only when your internet actually fails.**

UniFi Hotspot Gateway turns any small Linux box with Wi-Fi (a Raspberry Pi, a mini PC, a
VM) into a backup internet connection for a UniFi gateway such as the Dream Machine Pro.
It shows up in UniFi Network as a **UniFi 5G backup device**, so UniFi manages the failover
itself. Day to day, your phone is left alone. When your primary WAN goes down, the gateway
joins your phone's or tablet's Personal Hotspot within seconds and carries your network's
traffic. When the primary WAN comes back, it disconnects again.

![Dashboard while carrying failover traffic](docs/images/dashboard.png)

---

## Why

UniFi gateways fail over to a second WAN very well, but the usual ways to get a cheap
backup connection all have a catch:

| approach | catch |
|---|---|
| Travel router on WAN2, permanently joined to your phone | The phone has to keep its hotspot on all day, stay in range and charged, and UniFi's health checks use its data around the clock |
| Second ISP or cellular plan with its own modem | A monthly bill for a line you rarely use |
| UniFi 5G / LTE backup device | Extra hardware and a separate data plan |

UniFi Hotspot Gateway lets you **use the phone you already have, only when you need it**:

- **On-demand.** The hotspot is joined only while UniFi has actually failed over to it, and
  released again about a minute after your primary WAN recovers.
- **UniFi-native.** UniFi adopts it as a 5G backup device and creates a failover-only WAN
  for it automatically, so failover and failback are UniFi's own logic and you see
  everything in UniFi Network. It connects over your LAN: no spare WAN port and no
  configuration on the gateway.
- **No new hardware or plan.** Any Debian-family Linux host with a Wi-Fi adapter works.
- **Friendly.** A clean web interface, a one-command installer that sets everything up, a
  *Test Failover* button, and an activity log of every failover.

## Features

- Appears in UniFi Network as a **U5G Max** in failover mode; UniFi adds the hidden
  "UniFi 5G A" failover-only WAN on adoption.
- Answers UniFi's WAN health checks while idle, so the backup WAN stays *ready* without
  touching the hotspot.
- Detects a real failover from the traffic UniFi sends and joins the hotspot within a few
  seconds (about 3 s in testing).
- Several hotspots with priorities (e.g. your phone first, a partner's phone second).
- Configurable **disconnect delay** (default 60 s) to ride out a flapping primary WAN.
- Honest failure reporting: with no reachable hotspot, the backup WAN is reported down.
- Web UI with dashboard, live topology, hotspot management, nearby-network scan, activity
  log and settings; light and dark mode; works on phones.
- Secure by default: first-run password setup (local network only until set), hashed
  password, sign-in throttling, strict Content-Security-Policy. See [SECURITY.md](SECURITY.md).
- An installer and uninstaller that handle every package, kernel module and system setting.

## How it works (in one minute)

```
  UniFi gateway (e.g. UDM Pro)                      this gateway                      phone
 ┌─────────────────────────┐   GRE tunnel over   ┌────────────────────┐   Wi-Fi     ┌──────────┐
 │ WAN1 ── internet        │   your LAN          │ eth0         wlan0 │ ~~~~~~~~~▶  │ Personal │ ──▶ cellular
 │ "UniFi 5G A" (failover) │ ═══════════════════▶│  standby / active  │ (only when  │ Hotspot  │
 └─────────────────────────┘                     └────────────────────┘  needed)    └──────────┘
```

1. **Adoption.** The gateway speaks UniFi's device protocol and presents itself as a 5G
   backup device. After you click *Adopt*, UniFi builds a GRE tunnel to it and adds a
   failover-only WAN called "UniFi 5G A".
2. **Standby.** UniFi constantly health-checks every WAN. The gateway answers those checks
   itself, so UniFi sees a healthy backup WAN while the phone is untouched.
3. **Failover.** When WAN1 fails, UniFi moves your network's traffic into the tunnel. The
   gateway recognises real client traffic (many different destinations, not the handful of
   health-check targets), joins the hotspot and forwards everything through it.
4. **Failback.** When WAN1 is healthy again, UniFi moves traffic back. Once no client
   traffic has arrived for the disconnect delay, the gateway leaves the hotspot.

Read [How it works](docs/how-it-works.md) for the full picture, or the
[technical architecture](docs/architecture.md) to work on the code.

## Requirements

| | |
|---|---|
| **UniFi** | A UniFi gateway whose UniFi Network supports UniFi 5G backup devices. Tested: UDM Pro (UniFi OS 6.0.19) and UniFi Network 10.6.x |
| **Host** | Debian 12/13, Raspberry Pi OS or Ubuntu; Python ≥ 3.9; root access. Tested: Raspberry Pi Zero 2 W, and a Debian 13 VM with a passed-through Wi-Fi card |
| **Network** | A **wired** connection on the same LAN as the UniFi gateway (for a VM: bridged, not NAT) |
| **Wi-Fi** | A Wi-Fi adapter that supports client (station) mode. Built-in Raspberry Pi Wi-Fi is fine |
| **Hotspot** | A phone, tablet or travel router with a Wi-Fi hotspot (WPA2/WPA3-Personal or open); IPv4 |

Dedicate the host to this job: the installer hands the Wi-Fi adapter to NetworkManager and
uses it only for the hotspot.

## Quick start

**1. Install** on the host. It takes about a minute and is safe to re-run for upgrades.

```bash
git clone https://github.com/zachdekoning/unifi-hotspot-gateway.git
```

```bash
cd unifi-hotspot-gateway
```

```bash
sudo ./install.sh
```

The installer finishes with the address of the web interface and your next steps:

```
──────────────────────────────────────────────────────────────────────
  UniFi Hotspot Gateway is installed and running
──────────────────────────────────────────────────────────────────────

  Configure it in your browser:
      http://192.168.1.50:8088/

  Next steps
   1. Open the address above and choose a password.
      Until you do, anyone on your local network can change its settings.
   2. In UniFi Network → UniFi Devices, click Adopt on the new "U5G Max".
      UniFi then adds a hidden failover-only WAN ("UniFi 5G A") through this gateway.
   3. On the Hotspots page, add your phone's or tablet's Personal Hotspot.
   4. On the Dashboard, press Test Failover to check the hotspot works.
```

**2. Choose a password.** Open that address. The first visit asks you to set a password
for the web interface; until you do, it is open to devices on your local network only.

![First visit: choose a password](docs/images/first-run.png)

**3. Adopt it in UniFi.** In UniFi Network → *UniFi Devices*, the gateway appears as a new
**U5G Max**. Click **Adopt**. Shortly after, it shows as online and UniFi has added a
failover-only WAN for it.

**4. Add your hotspot.** On the *Hotspots* page, click **Add Hotspot** (or **Scan Nearby**
and pick it from the list) and enter its name and password exactly as shown on the phone.

![Adding a hotspot](docs/images/add-hotspot.png)

> **iPhone / iPad:** turn on *Settings → Personal Hotspot → Allow Others to Join*. If the
> host's Wi-Fi is 2.4 GHz only (e.g. Raspberry Pi Zero 2 W), also turn on
> *Maximize Compatibility*. iOS advertises the hotspot mainly while that screen is open;
> the gateway asks for it by name, which normally wakes it. If a join fails, open the
> screen and try again.

**5. Test it.** On the *Dashboard*, press **Test Failover**. The gateway joins the hotspot
for 10 minutes so you can see it work; **End Test** releases it after the disconnect delay.
For the real thing, unplug your primary WAN: UniFi fails over to "UniFi 5G A", the gateway
joins the hotspot within a few seconds, and your network stays online.

## Screenshots

| | |
|---|---|
| ![Dashboard in dark mode, standby](docs/images/dashboard-dark.png) | ![Hotspots](docs/images/hotspots.png) |
| **Dashboard** (dark mode): standby, adopted, tunnel up | **Hotspots**: tried in priority order |
| ![Nearby networks](docs/images/scan.png) | ![Activity log](docs/images/activity.png) |
| **Scan Nearby**: add a hotspot in one click | **Activity**: every failover, test and failback |
| ![Settings](docs/images/settings.png) | <img src="docs/images/mobile.png" alt="Phone layout" width="220"> |
| **Settings**: disconnect delay, password, device details | **Phone layout** |

## Day-to-day use

- **Dashboard states:** *Standby* (ready, hotspot not in use) → *Joining Hotspot* →
  *Active* (carrying traffic) → *Failing Back* (WAN1 is back; leaving shortly) → *Standby*.
  *Not Ready* means there is nothing to fail over to (no hotspot configured, or none
  reachable during an outage). UniFi then sees the backup WAN as down, which is the honest
  answer.
- **Disconnect delay** (*Settings*, default 60 s): how long the gateway keeps the hotspot after
  traffic stops, so a flapping primary WAN doesn't make it join and leave repeatedly.
- **Several hotspots:** the highest-priority enabled hotspot in range is used.
- **Data use:** none while idle. During an outage, your network's traffic uses the phone's
  data plan, so consider pausing large downloads and cloud backups.

### Command line

```bash
sudo uhg status            # full status as JSON
sudo uhg url               # web interface address(es)
sudo uhg reset-password    # forgot the web password: the UI then asks for a new one
sudo uhg forget            # clear adoption state (then Forget and Adopt again in UniFi)
journalctl -u uhg -f       # live log
```

### Updating

```bash
~/unifi-hotspot-gateway/update.sh
```

`update.sh` works from any directory. It pulls the latest version and runs the installer
(asking for `sudo`) only if new commits arrived; otherwise it says it's already up to date.
Settings, hotspots and adoption are kept. Options:

| | |
|---|---|
| `--check` | only report whether an update is available (exit code 10 if so) |
| `--force` | reinstall even if nothing new was pulled |
| `-- <options>` | pass options to `install.sh`, e.g. `-- --no-start` |

It only fast-forwards: if you edited files in the checkout and they clash with the update,
it stops with git's message and installs nothing.

### Uninstalling

```bash
sudo ./install.sh --uninstall
```

This stops the service and removes everything the installer added, and re-enables any
Wi-Fi profiles it had disabled. Your configuration in `/etc/uhg` and `/var/lib/uhg` is kept
unless you delete it. Then **Forget** the device in UniFi Network, which also removes the
"UniFi 5G A" WAN.

## Documentation

| | |
|---|---|
| [How it works](docs/how-it-works.md) | The idea, the failover lifecycle and the trade-offs, without code |
| [Architecture](docs/architecture.md) | Technical reference: protocol, adoption, tunnel, datapath, state machine, web API |
| [Configuration](docs/configuration.md) | Every setting in `/etc/uhg/config.json` |
| [Running in a container](docs/container.md) | Docker and Kubernetes: what the image needs from the host |
| [Troubleshooting](docs/troubleshooting.md) | Adoption, hotspot and failover problems, and how to diagnose them |
| [Security](SECURITY.md) | Security model and how to report a vulnerability |
| [Contributing](CONTRIBUTING.md) | Development setup and the test suites |
| [Changelog](CHANGELOG.md) | Release history |
| [License](LICENSE) | MIT |

## Limitations

- **It emulates a UniFi device.** It is tested against the UniFi versions listed above, and
  a future UniFi release could change the behaviour it relies on. Nothing is ever flashed:
  when UniFi asks for a firmware upgrade, the gateway just reports the new version (see
  [architecture §4.1](docs/architecture.md#41-firmware-version)).
- **IPv4 only** through the backup WAN.
- **The first seconds of an outage fail fast.** Until the hotspot is joined, new connections
  through the backup WAN are refused rather than left hanging; apps retry and carry on once
  it is up.
- **UniFi shows cellular details** (signal, "SIM", carrier) for the device; the gateway fills
  them with the hotspot's name and Wi-Fi signal.
- One hotspot is used at a time; there is no load balancing across hotspots.

## Disclaimer

This is an independent project, not affiliated with, endorsed by or supported by
Ubiquiti Inc. UniFi, UniFi Dream Machine and U5G are trademarks of Ubiquiti Inc., used here
only to describe compatibility. Use at your own risk.

## License

[MIT](LICENSE) © 2026 Zach de Koning
