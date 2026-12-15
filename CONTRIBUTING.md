# Contributing

Thanks for helping. Read [docs/architecture.md](docs/architecture.md) first: it explains
how the pieces fit together and which UniFi behaviours the code depends on.

## Layout

```
install.sh            installer / uninstaller (the only supported way to set up a host)
uhg/                  the daemon (Python ≥ 3.9, stdlib + cryptography)
uhg/ui.html           the web interface (a single file, no build step, no external resources)
tests/                unit, network-namespace, browser and controller tests
tools/screenshots/    demo server + script that regenerates docs/images/
docs/                 user and developer documentation
```

## Running from a checkout

The code runs directly from the repository, with no build step:

```bash
python3 -m unittest tests.test_units
```

To work on the web interface without any network setup, run the demo server, which uses
the real `web.py` and `ui.html` with mock data:

```bash
python3 tools/screenshots/demo_server.py 18080 ACTIVE
```

Then open `http://127.0.0.1:18080/`. Use `STANDBY` instead of `ACTIVE` for the other state.

## Tests

| command | needs | what it checks |
|---|---|---|
| `python3 -m unittest tests.test_units` | Python, `python3-cryptography` | codec, parsing, payload, auth, the HTTP API, input validation |
| `sudo bash tests/netns_e2e.sh` | Linux root, `nft`, `ip`, `conntrack`, `curl`, `dig`, `ping`, `ethtool` | the real datapath and state machine in namespaces: health checks, failover, path-MTU detection and clamping, failback, web API (27 checks) |
| `sudo bash tests/container_e2e.sh IMAGE` | a throwaway Linux VM with Docker, `mac80211_hwsim`, `hostapd`, `dnsmasq`, `dig` | the container image with real WPA2, DHCP and GRE, next to Tailscale's firewall rule |
| `tests/ui_xss/run.sh` | node + Playwright with Chromium | no XSS with hostile values in every field |
| `UHG_PASS=… python3 tests/it_controller_adoption.py` | a **test** UniFi Network controller | real adoption, config push, the tunnel WAN, Forget |
| `UHG_PASS=… python3 tests/it_firmware_update.py` | a **test** controller, plus internet access | the "Update available" notice clears via the catalog check and via *Update* |

Never point the controller test at a production controller: it adopts and forgets a fake
device. Run a separate UniFi Network instance (for example the official Debian package or
a container) for it.

Please run the unit tests and the namespace test before opening a pull request. Run the
XSS test too if you touch `ui.html` or `web.py`.

## Screenshots

After changing the UI, regenerate the images in `docs/images/`:

```bash
tools/screenshots/run.sh
```

## Guidelines

- **Keep the host safe.** Never use a shell (`shell=True`, `os.system`). Pass commands as
  argument lists, and validate anything from outside (browser, DHCP, controller) before it
  reaches a command or the page.
- **Keep the installer complete.** Any package, kernel module or system setting the daemon
  needs belongs in `install.sh`, and `--uninstall` must undo it.
- **Don't break UniFi.** Changes to the inform payload can stall provisioning for a whole
  site ([architecture §4](docs/architecture.md#4-what-the-gateway-reports)). Test against a
  test controller.
- **Document behaviour you observe.** If you see UniFi doing something new (different
  health checks, a new config key), describe it in the architecture doc, with the UniFi
  version you saw it on.
- Style: standard library first, small modules, comments that explain *why*.
