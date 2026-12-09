# Troubleshooting

Start with the live log. Almost every problem shows up there with a clear message:

```bash
journalctl -u uhg -f
```

and the full status:

```bash
sudo uhg status
```

## Installation

**"could not detect the LAN interface"** / **"no wireless interface found"**: the installer
picks the interface with the IPv4 default route as LAN and the first `iw dev` interface as
Wi-Fi. Set them explicitly:

```bash
sudo UHG_LAN=enp1s0 UHG_WIFI=wlp2s0 ./install.sh
```

**"NetworkManager reports wlan0 as unmanaged"**: other NetworkManager configuration
excludes the adapter. Check `/etc/NetworkManager/conf.d/` and
`/etc/NetworkManager/NetworkManager.conf` for `unmanaged-devices`.

**A VM gets no tunnel**: the VM's network must be **bridged** onto the LAN, not NAT. UniFi
builds the tunnel to the address the device reports, which must be reachable from the UDM.

## Adoption

**The device doesn't appear in UniFi Devices.**

- The log should show informs being sent. `unreachable` means no controller answered:
  check that the UDM is the host's default gateway, or set `inform_url` (see
  [configuration](configuration.md)).
- `HTTP 400` repeated: the controller can't decrypt the informs; the agent resets to the
  default key after three. If it persists, run `sudo uhg forget`, restart, and Forget the
  device in UniFi.

**Adopt seems to work, then "Connection Interrupted" / stays "Adopting".** This is the
SSH-adoption path ([architecture §3](architecture.md#3-adoption)). Make sure
`report_host_netmask` is `true` (the default), restart, and click Adopt again.

**Provisioning stalls for all devices on a site** after experimenting with modified
payloads: UniFi requires certain `mbb.radio` fields ([architecture §4](architecture.md#4-what-the-gateway-reports)).
Don't remove them.

**UniFi shows "Update available" for the gateway.** Usually it clears by itself within a
day (the daily catalog check). Clicking *Update* in UniFi is harmless: nothing is
downloaded or flashed, the gateway just reports the new version and stays Online. If it
keeps coming back, check *Reported Firmware* under *Settings → Device* for a catalog error
(the host needs HTTPS access to `fw-update.ui.com`), and that `firmware_auto` isn't `false`.

**Moved to a new host and now there are two U5G devices.** The device identity is the LAN
MAC. Forget the old device in UniFi (which also removes its "UniFi 5G A" WAN).

## Hotspot

**Join fails with "could not be found".**

- iPhone/iPad: keep *Settings → Personal Hotspot* open while testing, and turn on
  *Maximize Compatibility* if the host's Wi-Fi is 2.4 GHz only.
- Use *Scan Nearby* to see what the adapter can actually see, and check that the name
  matches exactly, including apostrophes (`’` vs `'`).

**Join fails with a secrets or authentication error**: wrong password. Edit the hotspot
and enter it again.

**"wlan0 is in use by …" on the dashboard**: another NetworkManager profile is connected on
the adapter. Re-run the installer (it disables autoconnect on other Wi-Fi profiles) or
disconnect it with `nmcli dev disconnect wlan0`.

**Connected, but no traffic flows during a test**: check that the phone has mobile data. On
the host, `ping -I wlan0` is expected to fail: by design the hotspot's routes live only in
the policy table used for tunnel traffic, not in the main routing table.

## Failover

**UniFi doesn't fail over to "UniFi 5G A".** UniFi only uses a backup WAN it considers
healthy. On the dashboard the state should be *Standby*, not *Not Ready*. *Not Ready* with
"no hotspots configured" means you need to add one.

**The gateway doesn't react when WAN1 fails.** In the log, look for
`STANDBY -> ACTIVATING (client demand: …)`. If nothing appears, check
`sudo uhg status | grep -A3 demand` during the outage. If demand stays at 0, UniFi isn't
sending traffic into the tunnel yet (its own detection takes a moment).

**It joins the hotspot without an outage (false trigger).** Look at the reason in
*Activity*. If UniFi's health checks moved to new addresses, they are normally learned
within a minute. Add the /24 to `probe_prefixes` to fix it permanently, or raise
`trigger_prefixes`.

**It stays on the hotspot after WAN1 is back.** It disconnects once no client traffic has
arrived for the disconnect delay plus 20 s (about 80 s by default). While a *Test
Failover* is running it stays connected until you press *End Test*. Check
`sudo uhg status` for `demand`: if it stays above 0, something on your network is still
using the backup WAN (e.g. a policy route in UniFi pinning a client to it).

**On the hotspot, some sites load but images or downloads stall.** This is an MTU
problem: the phone's mobile connection carries smaller packets than the tunnel, and the
"too big" messages get lost. On the dashboard, *Hotspot Link → MTU* shows the value in use.
If it says *safe default (could not measure)* or the problem persists with the detected
value, set *Settings → Hotspot MTU* to *Manual* and 1280 (always works), then raise it
until things break if you want the last few percent of throughput. To check by hand while
the hotspot is connected:
`ping -M do -s 1372 -I <hotspot IP> 1.1.1.1` (1372 + 28 = 1400 bytes).

## Web interface

**Forgot the password:**

```bash
sudo uhg reset-password
```

The next visit asks for a new one.

**"host name not allowed"**: you reached the UI with a DNS name that isn't local. Add it to
`web_allowed_hosts` ([configuration](configuration.md#web-interface)).

**"too many attempts"**: five wrong passwords lock that device out for a minute (longer
with repeated failures). Wait, or restart the service.

## Collecting a diagnostic report

When asking for help, include:

```bash
sudo uhg status
```

```bash
journalctl -u uhg --since "1 hour ago" --no-pager
```

```bash
ip -d link show gre1; ip rule; ip route show table 100; sudo nft list table inet uhg
```

The status output contains no passwords. Check the log for SSIDs you'd rather not share.
