# UniFi Hotspot Gateway as a container. See docs/container.md for how to run it:
# it needs the host's network namespace, NET_ADMIN, and a one-off privileged `host-setup`.
FROM debian:13-slim

# The same packages install.sh puts on a host, plus what the container has to bring itself:
# a private D-Bus + wpa_supplicant for NetworkManager, kmod/procps for host-setup, and
# iptables to get past the firewall rules of Tailscale and Docker itself.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates \
        conntrack \
        dbus-daemon \
        iproute2 \
        iptables \
        iputils-ping \
        iw \
        kmod \
        network-manager \
        nftables \
        procps \
        python3 \
        python3-cryptography \
        wpasupplicant \
    && rm -rf /var/lib/apt/lists/* /etc/NetworkManager/conf.d/* /usr/lib/NetworkManager/conf.d/*

COPY uhg /opt/uhg/uhg
COPY docker/dbus.conf docker/lib.sh /opt/uhg/docker/
COPY docker/entrypoint.sh docker/host-setup.sh /opt/uhg/docker/
COPY docker/NetworkManager.conf /etc/NetworkManager/NetworkManager.conf
COPY docker/uhg /usr/local/sbin/uhg

# Config (hotspot passwords, web password hash) and adoption state live together in /data.
# LANG: without a UTF-8 locale nmcli prints "Alex’s iPhone" as "Alex?s iPhone".
ENV LANG=C.UTF-8 \
    PYTHONPATH=/opt/uhg \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UHG_CONFIG=/data/config.json \
    UHG_STATE=/data/state.json
VOLUME /data

EXPOSE 8088

ENTRYPOINT ["/opt/uhg/docker/entrypoint.sh"]
CMD ["run"]
