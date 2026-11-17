#!/bin/sh
# camera_setup.sh - run this ON THE CAMERA (UART root shell) for direct mode.
#
# Usage:
#   sh camera_setup.sh [HOST_IP] [CAMERA_IP] [IFACE]
#
# Defaults match the factory config in /usr/bin/config_network.sh:
#   camera 192.168.201.142/24, gateway/host 192.168.201.1, interface eonet.
#
# This only changes the camera's IPv4 route/DNS. It does not install a CA:
# this firmware has no CA store and does not verify the HTTPS server cert.

set -eu

HOST_IP="${1:-192.168.201.1}"
CAMERA_IP="${2:-192.168.201.142}"
IFACE="${3:-eonet}"
DNS_IP="${4:-1.1.1.1}"

echo "[*] interface=$IFACE camera=$CAMERA_IP/24 host/gateway=$HOST_IP dns=$DNS_IP"

ifconfig "$IFACE" "$CAMERA_IP" netmask 255.255.255.0 up
# Replace the old default route instead of stacking another one.
route del default 2>/dev/null || true
route add default gw "$HOST_IP"
echo "nameserver $DNS_IP" > /etc/resolv.conf

echo "[*] routes:"
route -n
echo "[*] test:"
ping -c 2 "$HOST_IP" || true

cat <<'EOF'

If ciapp immediately overwrites the address/route, pause it first:
  kill -STOP $(pidof ciapp)
  sh camera_setup.sh 192.168.201.1 192.168.201.142 eonet
  kill -CONT $(pidof ciapp)

Check that there is no CA store (expected on this firmware):
  ls -ld /etc/ssl /etc/ssl/certs 2>/dev/null || echo "brak /etc/ssl/certs"
EOF
