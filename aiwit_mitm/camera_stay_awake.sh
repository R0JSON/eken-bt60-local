#!/bin/sh
# camera_stay_awake.sh - disable ciapp's standby/exit logic on an EKEN BT60 Plus.
#
# Run ON THE CAMERA as root (UART shell). This is a battery camera: ciapp is
# supposed to enter standby after ~15 s without a command-server heartbeat.
# Patching the standby setter makes the app stay in its main loop; the loop
# keeps sending the MCU keepalive command, so the MCU should not cut power.
#
# Usage:
#   sh camera_stay_awake.sh live        # patch the running process (temporary)
#   sh camera_stay_awake.sh persistent  # patch /system/bin/ciapp via bind mount
#   sh camera_stay_awake.sh boot        # install /etc/init.d/rc.final hook (survives reset)
#   sh camera_stay_awake.sh unboot      # remove the boot hook
#   sh camera_stay_awake.sh verify      # show patched instruction bytes
#   sh camera_stay_awake.sh restore     # remove persistent bind mount, restart
#
# The patch replaces the first instruction of FUN_0005c9cc (cmd_server_set_standby)
# with ARM `bx lr` (bytes 1e ff 2f e1). All standby reasons become no-ops.
# It also no-ops set_wow_info(), set_reboot_soc(), set_reboot_sys() and the
# fatal-reboot handler. On the BT60 a PIR wake ends in set_wow_info(), so the
# SoC can otherwise power-cycle every ~4 s even while the 15 s standby patch is
# active.
#
# live patch virtual addresses:
#   0x5c9cc  cmd_server_set_standby
#   0x2aa08  qrcode_run 180 s branch (NOP)
#   0x29214  set_wow_info
#   0x29304  set_reboot_soc
#   0x293ac  set_reboot_sys
#   0x29358  fatal reboot handler
# file offset = vaddr - 0x10000
#
# WARNING: no-oping set_wow_info keeps the camera awake and will drain the
# battery. Use this only on the bench / with a lab supply.

set -u

BIN=/system/bin/ciapp
[ -f "$BIN" ] || BIN=/usr/bin/ciapp
# /mnt/UDISK is only 320 KB; use tmpfs for the patched 1.3 MB binary.
PATCHED=/tmp/ciapp_patched
LIVE_ADDR=$((0x5c9cc))
FILE_OFF=$((0x4c9cc))
QR_ADDR=$((0x2aa08))
QR_FILE_OFF=$((0x1aa08))
# Main loop: skip the 2 s "factory not connect" wait for wakeup_type >= 4.
# REA: FUN_00016a7c at 0x177b4 (bhi 0x177d4).  On a power-cycle/reconnect
# boot the camera gives up before Wi-Fi associates, then enters standby.
FACTORY_ADDR=$((0x177b4))
FACTORY_FILE_OFF=$((0x77b4))
WOW_ADDR=$((0x29214))
WOW_FILE_OFF=$((0x19214))
# set_other_data_flag(1): sends MCU command 0x1f=1 just before set_wow_info().
# This is the byte that actually tells the MCU to cut the SoC power.
OTHER_FLAG_ADDR=$((0x294d0))
OTHER_FLAG_FILE_OFF=$((0x194d0))
REBOOT_SOC_ADDR=$((0x29304))
REBOOT_SOC_FILE_OFF=$((0x19304))
REBOOT_SYS_ADDR=$((0x293ac))
REBOOT_SYS_FILE_OFF=$((0x193ac))
FATAL_ADDR=$((0x29358))
FATAL_FILE_OFF=$((0x19358))
# cmd_server_start: cmp r8,#4 -> cmp r8,#0x14.  The camera otherwise gives up
# after ~10 s, before its Wi-Fi link has passed any packets on a cold PIR boot.
RETRY_ADDR=$((0x5db68))
RETRY_PATCH_BYTES='\024\000\130\343'
PATCH_BYTES='\036\377\057\341'
QR_PATCH_BYTES='\000\000\240\341'
ZERO_WORD='\000\000\000\000'

say() { echo "[*] $*"; }
die() { echo "[-] $*" >&2; exit 1; }

need_root() {
    uid=$(grep '^Uid:' /proc/self/status | awk '{print $2}')
    [ "$uid" = "0" ] || die "run as root"
}

pid_ciapp() {
    pidof ciapp 2>/dev/null | awk '{print $1}'
}

show_bytes_mem() {
    pid="$1"
    dd if="/proc/$pid/mem" bs=4 count=1 skip=$((LIVE_ADDR / 4)) 2>/dev/null \
        | hexdump -v -e '1/1 "%02x "'
    echo
}

show_word_mem() {
    pid="$1"
    addr="$2"
    dd if="/proc/$pid/mem" bs=4 count=1 skip=$((addr / 4)) 2>/dev/null \
        | hexdump -v -e '1/1 "%02x "'
    echo
}

show_qr_bytes_mem() {
    pid="$1"
    dd if="/proc/$pid/mem" bs=4 count=1 skip=$((QR_ADDR / 4)) 2>/dev/null \
        | hexdump -v -e '1/1 "%02x "'
    echo
}

show_bytes_file() {
    [ -f "$PATCHED" ] || die "$PATCHED does not exist"
    dd if="$PATCHED" bs=1 count=4 skip=$FILE_OFF 2>/dev/null \
        | hexdump -v -e '1/1 "%02x "'
    echo
}

show_qr_bytes_file() {
    [ -f "$PATCHED" ] || die "$PATCHED does not exist"
    dd if="$PATCHED" bs=1 count=4 skip=$QR_FILE_OFF 2>/dev/null \
        | hexdump -v -e '1/1 "%02x "'
    echo
}

show_word_file() {
    off="$1"
    [ -f "$PATCHED" ] || die "$PATCHED does not exist"
    dd if="$PATCHED" bs=1 count=4 skip="$off" 2>/dev/null \
        | hexdump -v -e '1/1 "%02x "'
    echo
}

patch_live() {
    pid=$(pid_ciapp)
    if [ -z "$pid" ]; then
        say "ciapp is not running; starting $BIN"
        setsid "$BIN" >/tmp/ciapp_awake.log 2>&1 &
        i=0
        while [ "$i" -lt 20 ]; do
            sleep 0.25
            pid=$(pid_ciapp)
            [ -n "$pid" ] && break
            i=$((i + 1))
        done
    fi
    [ -n "$pid" ] || die "ciapp is not running"
    say "live-patching ciapp pid=$pid at 0x$(printf '%x' "$LIVE_ADDR")"
    # One 4-byte write to the code page. Root usually has CAP_SYS_PTRACE, so
    # /proc/pid/mem can write even to an r-x mapping. If this fails, use the
    # persistent mode below.
    if ! printf "$PATCH_BYTES" | dd of="/proc/$pid/mem" bs=4 count=1 \
            seek=$((LIVE_ADDR / 4)) conv=notrunc 2>/dev/null; then
        die "live patch failed (kernel/ptrace restriction); use: sh $0 persistent"
    fi
    # QR distribution mode has a separate 180 s timeout in qrcode_run().
    # NOP the `bhi` at 0x2aa08 so it never expires.
    printf "$QR_PATCH_BYTES" | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((QR_ADDR / 4)) conv=notrunc 2>/dev/null || true
    # Skip the 2 s factory-timeout check for wakeup_type >= 4.  Without this
    # a cold/power-cycle boot exits before the XR806 Wi-Fi link is usable.
    printf "$QR_PATCH_BYTES" | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((FACTORY_ADDR / 4)) conv=notrunc 2>/dev/null || true
    # Let cmd_server_start keep retrying until the Wi-Fi link is usable.
    printf "$RETRY_PATCH_BYTES" | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((RETRY_ADDR / 4)) conv=notrunc 2>/dev/null || true
    # The PIR wake path ends with set_wow_info() -> MCU standby.  On this
    # firmware every PIR wake can therefore power-cycle the SoC after ~4 s.
    # Disable the MCU sleep/reboot helpers and the fatal reboot handler.
    for addr in "$WOW_ADDR" "$OTHER_FLAG_ADDR" "$REBOOT_SOC_ADDR" "$REBOOT_SYS_ADDR" "$FATAL_ADDR"; do
        printf "$PATCH_BYTES" | dd of="/proc/$pid/mem" bs=4 count=1 \
            seek=$((addr / 4)) conv=notrunc 2>/dev/null || true
    done
    # Clear the standby flag and the 15 s base so a process that is just about
    # to exit gets a fresh window.
    printf "$ZERO_WORD" | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x1736b8 / 4)) conv=notrunc 2>/dev/null || true
    printf "$ZERO_WORD" | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x1736bc / 4)) conv=notrunc 2>/dev/null || true
    # nn_thread_main waits for DAT_001637c8 and gives up after DAT_0015c778 ms.
    # On the bench the NN/model start can exceed that before the cloud link is
    # ready, which makes ciapp exit and the MCU sleep.  Extend it for bench use.
    printf '\377\377\377\177' | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x15c778 / 4)) conv=notrunc 2>/dev/null || true
    say "standby bytes now: $(show_bytes_mem "$pid")"
    say "expected         : 1e ff 2f e1"
    say "QR bytes now     : $(show_qr_bytes_mem "$pid")"
    say "factory skip     : $(show_word_mem "$pid" "$FACTORY_ADDR")"
    say "expected         : 00 00 a0 e1"
    say "retry cmp        : $(show_word_mem "$pid" "$RETRY_ADDR")"
    say "expected         : 14 00 58 e3"
    say "set_wow_info     : $(show_word_mem "$pid" "$WOW_ADDR")"
    say "set_other_flag   : $(show_word_mem "$pid" "$OTHER_FLAG_ADDR")"
    say "set_reboot_soc   : $(show_word_mem "$pid" "$REBOOT_SOC_ADDR")"
    say "set_reboot_sys   : $(show_word_mem "$pid" "$REBOOT_SYS_ADDR")"
    say "fatal_reboot     : $(show_word_mem "$pid" "$FATAL_ADDR")"
    say "all expected     : 1e ff 2f e1"
}

patch_persistent() {
    [ -f "$BIN" ] || die "$BIN not found"
    say "copying $BIN -> $PATCHED"
    cp -f "$BIN" "$PATCHED" || die "copy failed (is /mnt/UDISK mounted?)"
    say "patching file offset 0x$(printf '%x' "$FILE_OFF")"
    printf "$PATCH_BYTES" | dd of="$PATCHED" bs=1 seek=$FILE_OFF conv=notrunc 2>/dev/null \
        || die "dd patch failed"
    say "patching QR timeout at 0x$(printf '%x' "$QR_FILE_OFF")"
    printf "$QR_PATCH_BYTES" | dd of="$PATCHED" bs=1 seek=$QR_FILE_OFF conv=notrunc 2>/dev/null \
        || die "dd QR patch failed"
    say "patching factory-timeout skip at 0x$(printf '%x' "$FACTORY_FILE_OFF")"
    printf "$QR_PATCH_BYTES" | dd of="$PATCHED" bs=1 seek=$FACTORY_FILE_OFF conv=notrunc 2>/dev/null \
        || die "dd factory patch failed"
    say "patching retry cmp at 0x4db68"
    printf "$RETRY_PATCH_BYTES" | dd of="$PATCHED" bs=1 seek=$((0x4db68)) conv=notrunc 2>/dev/null \
        || die "dd retry patch failed"
    for spec in \
        "$WOW_FILE_OFF:set_wow_info" \
        "$OTHER_FLAG_FILE_OFF:set_other_data_flag" \
        "$REBOOT_SOC_FILE_OFF:set_reboot_soc" \
        "$REBOOT_SYS_FILE_OFF:set_reboot_sys" \
        "$FATAL_FILE_OFF:fatal_reboot"; do
        off=${spec%%:*}
        name=${spec#*:}
        say "patching $name at 0x$(printf '%x' "$off")"
        printf "$PATCH_BYTES" | dd of="$PATCHED" bs=1 seek="$off" conv=notrunc 2>/dev/null \
            || die "dd $name patch failed"
    done
    sync
    say "standby bytes: $(show_bytes_file)"
    say "QR bytes     : $(show_qr_bytes_file)"

    pid=$(pid_ciapp)
    [ -n "$pid" ] && kill "$pid" 2>/dev/null
    sleep 1
    # Kill any supervisor/respawn attempt, then bind the patched file over the
    # squashfs copy.
    killall ciapp 2>/dev/null
    umount "$BIN" 2>/dev/null
    if ! mount -o bind "$PATCHED" "$BIN"; then
        die "bind mount failed; live patch only is available"
    fi
    say "starting patched ciapp"
    setsid "$BIN" >/tmp/ciapp_awake.log 2>&1 &
    sleep 1
    say "ciapp pid: $(pid_ciapp)"
    say "log: /tmp/ciapp_awake.log"
}

restore() {
    say "restoring original ciapp"
    killall ciapp 2>/dev/null
    sleep 1
    umount "$BIN" 2>/dev/null
    setsid "$BIN" >/tmp/ciapp.log 2>&1 &
    sleep 1
    say "ciapp pid: $(pid_ciapp)"
}

BOOT_SCRIPT=/etc/ciapp_stay_awake.sh
BOOT_HOOK=/etc/init.d/rc.final
BOOT_BEGIN='# BEGIN AIWIT STAY AWAKE'
BOOT_END='# END AIWIT STAY AWAKE'

install_boot() {
    need_root
    say "installing persistent boot hook"
    mount -o remount,rw / 2>/dev/null || true
    [ "$0" = "$BOOT_SCRIPT" ] || cp -f "$0" "$BOOT_SCRIPT" || die "cannot copy to $BOOT_SCRIPT"
    chmod +x "$BOOT_SCRIPT"
    [ -f "$BOOT_HOOK" ] || {
        printf '#!/bin/sh\n' > "$BOOT_HOOK" || die "cannot create $BOOT_HOOK"
        chmod +x "$BOOT_HOOK"
    }
    # Remove an older block, then append the current one.
    sed -i "/$BOOT_BEGIN/,/$BOOT_END/d" "$BOOT_HOOK" 2>/dev/null || true
    {
        echo "$BOOT_BEGIN"
        echo "i=0"
        echo "while [ \$i -lt 20 ]; do"
        echo "    if [ -n \"\$(pidof ciapp)\" ] && $BOOT_SCRIPT live >/tmp/ciapp_awake_patch.log 2>&1; then"
        echo "        break"
        echo "    fi"
        echo "    i=\$((i+1))"
        echo "    sleep 0.2"
        echo "done"
        echo "$BOOT_END"
    } >> "$BOOT_HOOK" || die "cannot update $BOOT_HOOK"
    sync
    say "hook installed in $BOOT_HOOK"
    say "script: $BOOT_SCRIPT"
    say "the next boot/reset should be patched automatically"
}

remove_boot() {
    need_root
    say "removing persistent boot hook"
    mount -o remount,rw / 2>/dev/null || true
    if [ -f "$BOOT_HOOK" ]; then
        sed -i "/$BOOT_BEGIN/,/$BOOT_END/d" "$BOOT_HOOK" 2>/dev/null || true
    fi
    rm -f "$BOOT_SCRIPT"
    sync
    say "removed"
}

case "${1:-live}" in
    live)
        need_root
        patch_live
        ;;
    persistent)
        need_root
        patch_persistent
        ;;
    verify)
        pid=$(pid_ciapp)
        if [ -n "$pid" ]; then
            echo "running standby: $(show_bytes_mem "$pid")"
            echo "running QR     : $(show_qr_bytes_mem "$pid")"
            echo "running wow    : $(show_word_mem "$pid" "$WOW_ADDR")"
            echo "running rboot  : $(show_word_mem "$pid" "$REBOOT_SOC_ADDR")"
            echo "running rsys   : $(show_word_mem "$pid" "$REBOOT_SYS_ADDR")"
            echo "running fatal  : $(show_word_mem "$pid" "$FATAL_ADDR")"
        fi
        if [ -f "$PATCHED" ]; then
            echo "file standby:    $(show_bytes_file)"
            echo "file QR:         $(show_qr_bytes_file)"
            echo "file wow:        $(show_word_file "$WOW_FILE_OFF")"
            echo "file rboot:      $(show_word_file "$REBOOT_SOC_FILE_OFF")"
            echo "file rsys:       $(show_word_file "$REBOOT_SYS_FILE_OFF")"
            echo "file fatal:      $(show_word_file "$FATAL_FILE_OFF")"
        fi
        ;;
    restore)
        need_root
        restore
        ;;
    boot)
        install_boot
        ;;
    unboot)
        remove_boot
        ;;
    *)
        echo "usage: sh $0 {live|persistent|boot|unboot|verify|restore}" >&2
        exit 1
        ;;
esac
