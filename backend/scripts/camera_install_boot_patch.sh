#!/bin/sh
# Install a tiny /etc/init.d/rc.final hook that patches ciapp early on every
# boot.  The hook only touches the running process; no writable partition is
# needed for a patched copy.
#
# Usage on the camera (root):
#   sh camera_install_boot_patch.sh install
#
# Without "install" it runs in boot-hook mode: wait for ciapp, then patch:
#   - cmd_server_set_standby -> bx lr
#   - set_wow_info           -> bx lr
#   - cmd_server_start retry limit 3 -> 20
#
# The last patch keeps cmd_server_start retrying while the XR806 Wi-Fi link is
# still associating, instead of sleeping after ~10 s.

set -eu
SELF=/etc/ciapp_boot_patch.sh
HOOK=/etc/init.d/rc.final
BEGIN='# BEGIN AIWIT BOOT PATCH'
END='# END AIWIT BOOT PATCH'

install_hook() {
    mount -o remount,rw /etc 2>/dev/null || true
    [ "$0" = "$SELF" ] || cp -f "$0" "$SELF"
    chmod +x "$SELF"
    [ -f "$HOOK" ] || printf '#!/bin/sh\n' > "$HOOK"
    sed -i "/$BEGIN/,/$END/d" "$HOOK" 2>/dev/null || true
    {
        echo "$BEGIN"
        echo "sh $SELF"
        echo "$END"
    } >> "$HOOK"
    sync
    echo "[*] installed $SELF"
    echo "[*] hook in $HOOK"
    sed -n "/$BEGIN/,/$END/p" "$HOOK"
}

if [ "${1:-}" = "install" ]; then
    install_hook
    exit 0
fi

# Boot-hook mode.
i=0
while [ "$i" -lt 200 ]; do
    P=$(pidof ciapp 2>/dev/null | awk '{print $1}')
    if [ -n "$P" ]; then
        printf '\036\377\057\341' | dd of="/proc/$P/mem" bs=4 count=1 \
            seek=$((0x5c9cc / 4)) conv=notrunc 2>/dev/null || true
        printf '\036\377\057\341' | dd of="/proc/$P/mem" bs=4 count=1 \
            seek=$((0x29214 / 4)) conv=notrunc 2>/dev/null || true
        printf '\024\000\130\343' | dd of="/proc/$P/mem" bs=4 count=1 \
            seek=$((0x5db68 / 4)) conv=notrunc 2>/dev/null || true
        break
    fi
    i=$((i + 1))
    sleep 0.1
done
