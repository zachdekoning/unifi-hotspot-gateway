"""Ad-hoc experiment: send one inform to a controller and print the decoded reply.

usage: python3 -I probe_inform.py URL MAC MODEL [AUTHKEY] [extra.json]
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from uhg import inform  # noqa: E402


def main():
    url, mac, model = sys.argv[1:4]
    key = sys.argv[4] if len(sys.argv) > 4 and sys.argv[4] != "-" else inform.DEFAULT_AUTHKEY
    payload = {
        "mac": mac, "model": model, "version": "8.0.4.19980", "ip": "192.168.1.50",
        "netmask": "255.255.255.0", "serial": mac.replace(":", "").upper(),
        "hostname": "U5G-Max", "default": key == inform.DEFAULT_AUTHKEY,
        "inform_url": url, "state": 1, "uptime": 120, "time": int(time.time()),
        "cfgversion": "?", "board_rev": 1,
    }
    if len(sys.argv) > 5:
        payload.update(json.loads(Path(sys.argv[5]).read_text()))
    pkt = inform.encode(json.dumps(payload).encode(), mac, key)
    req = urllib.request.Request(url, data=pkt, headers={"Content-Type": "application/x-binary",
                                                         "User-Agent": "AirControl Agent v1.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body = r.read()
            print("HTTP", r.status, len(body), "bytes")
    except urllib.error.HTTPError as e:
        print("HTTP", e.code, e.read()[:200])
        return
    if body[:4] == b"TNBU":
        p = inform.decode(body, key)
        print(json.dumps(json.loads(p.payload), indent=1))
    else:
        print(body[:500])


if __name__ == "__main__":
    main()
