#!/bin/sh
# Extend ciapp's cmd_server_start retry count without touching standby/PIR.
#
# On a cold PIR boot the XR806 Wi-Fi link can take longer than ciapp's three
# connect attempts.  This hook changes cmp r8,#4 to cmp r8,#0x14 so the camera
# keeps retrying until the link is usable, then exits normally.
#
# Run on the camera as root:
#   sh camera_install_retry_patch.sh install
#
# Boot-hook mode (no args) waits for ciapp and patches only 0x5db68.

set -eu
SELF=/etc/ciapp_retry_patch.sh
HOOK=/etc/init.d/rc.final
BEGIN='# BEGIN AIWIT RETRY PATCH'
END='# END AIWIT RETRY PATCH'
RETRY_ADDR=$((0x5db68))
RETRY_BYTES='\024\000\130\343'

install_hook() {
    mount -o remount,rw /etc 2>/dev/null || true
    [ "$0" = "$SELF" ] || cp -f "$0" "$SELF"
    chmod +x "$SELF"
    [ -f "$HOOK" ] || printf '#!/bin/sh\n' > "$HOOK"
    sed -i "/$BEGIN/,/$END/d" "$HOOK" 2>/dev/null || true
    {
        echo "$BEGIN"
        # Run in the background: rc.final runs before ciapp is started, and a
        # synchronous wait here would block the boot and never patch.
        echo "sh $SELF &"
        echo "$END"
    } >> "$HOOK"
    sync
    echo "[*] installed $SELF"
    sed -n "/$BEGIN/,/$END/p" "$HOOK"
}

if [ "${1:-}" = "install" ]; then
    install_hook
    exit 0
fi

i=0
while [ "$i" -lt 200 ]; do
    P=$(pidof ciapp 2>/dev/null | awk '{print $1}')
    if [ -n "$P" ]; then
        printf "$RETRY_BYTES" | dd of="/proc/$P/mem" bs=4 count=1 \
            seek=$((RETRY_ADDR / 4)) conv=notrunc 2>/dev/null || true
        break
    fi
    i=$((i + 1))
    sleep 0.1
done

# The XR806 re-associates several seconds after rc.final; the earlier static
# ARP write fails because eonet has no IPv4 address yet.  Retry until the link
# is up, then pin the backend MAC so the first TCP connect to 8891 works.
j=0
while [ "$j" -lt 600 ]; do
    if ifconfig eonet 2>/dev/null | grep -q 'inet addr:192.168.1.160'; then
        ip neigh replace 192.168.1.239 lladdr 4c:0f:3e:fd:4b:e8 \
            dev eonet 2>/dev/null && break
    fi
    j=$((j + 1))
    sleep 0.2
done
