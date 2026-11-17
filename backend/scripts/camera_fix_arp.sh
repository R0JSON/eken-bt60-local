#!/bin/sh
# Pin the local backend's Wi-Fi MAC in the camera's ARP table.
#
# On a cold PIR boot ciapp calls cmd_server_start() before the Wi-Fi link has
# resolved 192.168.1.239.  The kernel then returns EHOSTUNREACH and ciapp gives
# up after three tries.  A static neighbour entry makes the first connect work.
#
# Run on the camera as root, then reboot:
#   python3 aiwit_mitm/camera_serial.py script backend/scripts/camera_fix_arp.sh
#
# The hook is written to /etc/init.d/rc.final, which is on the persistent
# rootfs_data partition.

set -eu

BACKEND_IP=${AIWIT_BACKEND_IP:-192.168.1.239}
BACKEND_MAC=${AIWIT_BACKEND_MAC:-4c:0f:3e:fd:4b:e8}
IFACE=${AIWIT_IFACE:-eonet}
HOOK=/etc/init.d/rc.final

need_root() {
    uid=$(grep '^Uid:' /proc/self/status | awk '{print $2}')
    [ "$uid" = "0" ] || { echo "[-] run as root" >&2; exit 1; }
}

need_root
mount -o remount,rw /etc 2>/dev/null || true

# Apply immediately.
ip neigh replace "$BACKEND_IP" lladdr "$BACKEND_MAC" dev "$IFACE" 2>/dev/null || true

# Persist across boots.
[ -f "$HOOK" ] || printf '#!/bin/sh\n' > "$HOOK"
if ! grep -q 'BEGIN AIWIT STATIC ARP' "$HOOK" 2>/dev/null; then
    {
        echo '# BEGIN AIWIT STATIC ARP'
        echo "ip neigh replace $BACKEND_IP lladdr $BACKEND_MAC dev $IFACE 2>/dev/null || true"
        echo '# END AIWIT STATIC ARP'
    } >> "$HOOK"
fi
sync

echo "[*] static ARP:"
ip neigh show "$BACKEND_IP" 2>/dev/null || true
echo "[*] hook: $HOOK"
sed -n '/BEGIN AIWIT STATIC ARP/,/END AIWIT STATIC ARP/p' "$HOOK" 2>/dev/null || true
