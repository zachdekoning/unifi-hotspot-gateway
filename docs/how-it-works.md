# How it works

This page explains the idea behind UniFi Hotspot Gateway and what happens during a
failover, without going into code. For the technical reference, see
[architecture.md](architecture.md).

- [The problem](#the-problem)
- [The idea: become a UniFi 5G backup device](#the-idea-become-a-unifi-5g-backup-device)
- [Adoption: what UniFi sets up](#adoption-what-unifi-sets-up)
- [Standby: keeping the backup WAN "healthy" without the phone](#standby-keeping-the-backup-wan-healthy-without-the-phone)
- [Failover: telling health checks from real traffic](#failover-telling-health-checks-from-real-traffic)
- [Active: carrying the network](#active-carrying-the-network)
- [Failback: letting go of the phone](#failback-letting-go-of-the-phone)
- [When there is no hotspot](#when-there-is-no-hotspot)
- [A failover, second by second](#a-failover-second-by-second)
- [Trade-offs](#trade-offs)

## The problem

A UniFi gateway decides which WAN to use by **health-checking** every WAN all the time,
even the backups. It fails over only to a backup WAN that currently looks healthy.

That is exactly what makes a phone hotspot awkward as a backup. To look healthy, the backup
has to answer UniFi's checks continuously, so a travel router plugged into WAN2 would keep
the phone's hotspot busy 24/7: draining its battery, using its data, and failing as soon
as the phone leaves the house. If you only connect the hotspot *after* an outage starts,
UniFi has already decided the backup is down and won't use it.

We want both at once: a backup WAN that UniFi trusts at all times, and a phone that is only
used during an outage.

## The idea: become a UniFi 5G backup device

UniFi already has a product category built for "a backup link that sits on the LAN": the
**UniFi 5G / LTE backup** devices. You plug one into any switch port, adopt it, and UniFi
creates a special failover-only WAN that reaches the device through a tunnel across your
LAN.

UniFi Hotspot Gateway **behaves like one of those devices** (a U5G Max in failover mode).
From UniFi's point of view, you have adopted a 5G backup device. Behind the scenes, the
"cellular modem" is your phone's hotspot, and the gateway decides when to actually connect
to it.

Two good things follow:

- UniFi does all the WAN management: failover, failback, the WAN entry, statistics and
  notifications. We don't fight UniFi's logic; we plug into it.
- No WAN port or gateway configuration is needed. The device can sit anywhere on the LAN.

## Adoption: what UniFi sets up

1. The gateway announces itself to your UniFi controller the way UniFi devices do (the
   "inform" protocol: small encrypted status messages sent every few seconds).
2. It appears under *UniFi Devices* as a **U5G Max**. You click **Adopt**.
3. UniFi sends the device its own encryption key and its configuration. That configuration
   says "you are a 5G backup in failover mode, and your tunnel address is
   100.127.125.128".
4. UniFi creates a hidden, **failover-only WAN** named **"UniFi 5G A"** and builds a
   **GRE tunnel** from the gateway (UDM) to the device. GRE is a simple way to carry IP
   packets inside other IP packets, so the UDM can treat a box on its LAN as if it were a
   directly attached WAN link.

From then on, the UDM routes "UniFi 5G A" traffic into that tunnel, and the device is
responsible for getting it to the internet.

## Standby: keeping the backup WAN "healthy" without the phone

UniFi health-checks the tunnel WAN like any other. On a UDM Pro we observed three kinds of
check, all sent through the tunnel:

- short bursts of TCP connections to a few fixed internet addresses on port 443, about
  every 30 seconds;
- DNS lookups of `ping.ui.com`, sent to the device itself (a real 5G device acts as the
  DNS server for its WAN);
- pings, every 3 seconds, to the address that lookup returned.

In **standby**, the gateway answers all of them locally: it accepts the TCP connections,
answers the DNS lookup, and replies to the pings. UniFi sees a healthy, ready backup WAN.
The phone's hotspot is not touched and no mobile data is used.

## Failover: telling health checks from real traffic

When the primary WAN fails, UniFi starts sending your network's traffic into the tunnel.
The gateway has to notice this quickly and reliably. It can't do this by looking at the
sender: the UDM translates all traffic in the tunnel to the same address, so health checks
and your laptop's traffic arrive from the same place.

What differs is **where** the traffic is going:

- Health checks go to the **same few destinations** over and over.
- Real users go to **many different places** at once: video, messaging, updates, websites.

So the gateway counts distinct destination networks (and distinct DNS names looked up)
over a short window. A burst of several new destinations within seconds means UniFi has
failed over. The gateway also *learns* the destinations UniFi checks periodically while
idle, so a change in UniFi's check targets doesn't trigger false failovers.

## Active: carrying the network

Once triggered, the gateway joins the hotspot. It tries your hotspots in priority order and
probes for them by name, which wakes up iPhones that aren't currently advertising. Then it
switches modes:

- traffic from the tunnel is forwarded out through the hotspot, with address translation,
  just like a home router;
- health checks now go to the real internet, so UniFi measures the true quality of the
  backup link;
- DNS questions sent to the device are forwarded to the phone's DNS server.

The gateway's own traffic (updates, the web interface) keeps using your LAN. Only the
tunnel's traffic uses the phone.

## Failback: letting go of the phone

When the primary WAN recovers, UniFi moves traffic back to it. Nothing announces this, so
the gateway notices the **absence** of client traffic: once no new client destinations have
appeared for the **disconnect delay** (60 seconds by default), it enters *Failing Back*,
waits 20 more seconds for open connections to finish, and leaves the hotspot.

If client traffic returns during that window (for example, the primary WAN flaps), the
gateway stays connected. That is why the delay exists. After disconnecting, it goes back to
answering health checks in standby.

## When there is no hotspot

The gateway never claims to be a healthy backup when it has nothing to fail over to:

- **No hotspot configured:** it reports the backup WAN as down, so UniFi won't fail over
  to it.
- **Hotspot not reachable during an outage:** it keeps trying for 2 minutes, then reports
  the WAN as down (*Not Ready*). It keeps scanning in the background; if the hotspot
  appears it connects, and after 5 minutes it returns to standby so it is ready for the
  next attempt.

## A failover, second by second

A real failover recorded on a UDM Pro (unplugging WAN1, an iPad as the hotspot):

| time | what happened |
|---|---|
| 0 s | WAN1 unplugged. UniFi notices its own health checks failing. |
| UniFi's delay | UniFi declares WAN1 down and moves traffic to "UniFi 5G A". How long this takes is up to UniFi's own WAN monitoring. |
| +0 s | The gateway sees 7 new destination networks in its window: failover detected. |
| +3 s | Hotspot joined and forwarding: *Active*. The network is online again. |
| … | Traffic flows through the phone for as long as WAN1 is down. |
| WAN1 back | UniFi fails back to WAN1. Client traffic in the tunnel stops. |
| +60 s | Disconnect delay over: *Failing Back*. |
| +80 s | Hotspot left: *Standby*. The phone is free again. |

## Trade-offs

Being honest about the design choices:

- **Standby answers are synthetic.** While idle, UniFi believes the backup is healthy
  without actually testing the hotspot (that's the point: the phone stays off). If the
  phone is away during an outage, UniFi fails over to a link that then can't connect; after
  2 minutes the gateway reports it down. *Test Failover* lets you check the real path
  whenever you like.
- **A short gap at the start of an outage.** New connections are refused until the hotspot
  is up (a few seconds), so apps retry rather than hang.
- **It depends on UniFi's current behaviour.** The gateway emulates a device type and
  relies on how UniFi talks to it and checks it. A UniFi update could change that; the
  project is tested against specific versions (see the README).
- **Mobile data.** During an outage everything uses the phone's plan.

Next: the [technical architecture](architecture.md).
