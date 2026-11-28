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
# bx lr = 1e ff 2f e1, NOP = 00 00 a0 e1, cmp r8,#0x14 = 14 00 58 e3.
i=0
while [ "$i" -lt 200 ]; do
    P=$(pidof ciapp 2>/dev/null | awk '{print $1}')
    if [ -n "$P" ]; then
        printf '\036\377\057\341' >/tmp/ciapp_patch_word
        # standby setter, set_wow_info, set_other_data_flag, reboot helpers
        for A in 5c9cc 29214 294d0 29304 293ac 29358; do
            dd of="/proc/$P/mem" bs=4 seek=$((0x$A / 4)) conv=notrunc \
                </tmp/ciapp_patch_word 2>/dev/null || true
        done
        # Skip the 2 s factory wait for wakeup_type >= 4 and the QR timeout.
        printf '\000\000\240\341' >/tmp/ciapp_patch_word
        for A in 177b4 2aa08; do
            dd of="/proc/$P/mem" bs=4 seek=$((0x$A / 4)) conv=notrunc \
                </tmp/ciapp_patch_word 2>/dev/null || true
        done
        # cmd_server_start retry limit 3 -> 20
        printf '\024\000\130\343' >/tmp/ciapp_patch_word
        dd of="/proc/$P/mem" bs=4 seek=$((0x5db68 / 4)) conv=notrunc \
            </tmp/ciapp_patch_word 2>/dev/null || true
        rm -f /tmp/ciapp_patch_word
        break
    fi
    i=$((i + 1))
    sleep 0.1
done
