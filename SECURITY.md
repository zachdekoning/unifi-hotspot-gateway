# Security

## Reporting a vulnerability

Please **do not open a public issue** for security problems. Report them privately via
GitHub's *Security → Report a vulnerability* on this repository. Include the version
(`sudo uhg status | grep version`), what you found, and how to reproduce it. You will get an
answer as soon as possible.

## Security model

UniFi Hotspot Gateway runs as root on a host on your LAN, sits in the path of your
network's traffic during a failover, and stores your hotspot passwords. It is designed for
a home or small-office LAN where the local network is reasonably trusted.

### Web interface

- **First run:** until a password is set, the UI is reachable only from local-network
  addresses (loopback, RFC 1918, IPv6 ULA and link-local). The tunnel range (`100.64.0.0/10`)
  and the hotspot's own subnet never count as local. The first visitor is asked to set a
  password, so set one straight after installing.
- **Password storage:** PBKDF2-SHA256, 200,000 iterations, random salt. Never stored or
  logged in plain text. `sudo uhg reset-password` clears it.
- **Sessions:** random 256-bit tokens in an `HttpOnly`, `SameSite=Strict` cookie, valid 30
  days, kept in memory only (a restart signs everyone out). Changing the password signs out
  all other sessions. HTTP Basic auth is also accepted for scripts.
- **Brute force:** 5 failed sign-ins (form or Basic) lock that client out for 60 s, doubling
  up to 15 minutes.
- **CSRF:** cookie-authenticated requests that change anything must be `application/json`,
  which browsers can't send cross-site without a CORS preflight that is never granted.
- **DNS rebinding:** requests whose `Host` is a non-local DNS name are refused
  (configurable allow-list).
- **XSS:** every value is escaped or inserted as text. The page is served with a
  Content-Security-Policy that only allows its own script, using a per-response nonce, and
  it has no inline event handlers. `tests/ui_xss/run.sh` loads every page with hostile
  values (SSIDs are attacker-controlled: anyone nearby can broadcast one) and fails if
  anything executes.
- Saved hotspot passwords are never sent back to the browser.

### Input handling

No input from the browser, the hotspot's DHCP server or the UniFi controller is ever
passed to a shell. External programs (`nmcli`, `iw`, `ip`, `nft`) are run with argument
lists. The few `ip` commands built from strings only receive values that parsed as IPv4
addresses. API inputs are type-checked and bounded (SSID 1–32 bytes without control
characters; WPA passphrase 8–63 printable ASCII or 64 hex digits; bounded integers; real
booleans; at most 32 hotspots; 64 KB request bodies). Invalid input gets a 400, and
unexpected errors a generic 500, never a stack trace.

### Network exposure

- Tunnel traffic can only leave through the hotspot: policy routing ends in `unreachable`
  and the firewall rejects anything else, so failover traffic can never reach your LAN or
  the host's own uplink.
- Nothing new is accepted on the Wi-Fi interface, so the phone or other hotspot clients
  can't reach the host's services.
- The DNS responder and TCP acceptor only accept traffic arriving through the tunnel.
- The device talks to the controller with the same AES-128-GCM inform protocol as real
  UniFi devices. Firmware upgrade requests from the controller are ignored.

### Known limitations

- **The web UI uses plain HTTP.** Someone who can capture traffic on your LAN could read the
  password as you sign in. Use it on a trusted LAN. TLS is on the roadmap.
- **Hotspot passwords** are stored in `/etc/uhg/config.json` (root-only) and in
  NetworkManager's connection files (root-only). While a hotspot is being saved,
  its password briefly appears in the `nmcli` command line, visible to other local users
  via `ps`. Keep the host single-purpose.
- The adoption key (`/var/lib/uhg/state.json`, root-only) lets its holder talk to your
  controller as this device.
