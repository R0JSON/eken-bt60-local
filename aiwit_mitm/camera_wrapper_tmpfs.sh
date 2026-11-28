#!/bin/sh
# Install: tmpfs-backed ciapp wrapper + rcS watcher.
# The wrapper patches the real binary before exec, so the blocking TLS
# connect and standby NOPs apply before the first connect attempt.
set -e
cat > /etc/ciapp_early_patch.sh <<'EOF'
#!/bin/sh
mount -t tmpfs tmpfs /tmp 2>/dev/null
mkdir -p /tmp/orom
mount --bind / /tmp/orom 2>/dev/null
[ -f /etc/ciapp_wrap ] && mount -o bind /etc/ciapp_wrap /usr/bin/ciapp 2>/dev/null

(
  i=0
  pid=""
  while [ $i -lt 60 ]; do
    pid="$(pidof ciapp 2>/dev/null)"
    [ -n "$pid" ] || pid="$(pidof ciapp_real 2>/dev/null)"
    [ -n "$pid" ] && break
    i=$((i+1))
    sleep 1
  done
  if [ -n "$pid" ]; then
    printf '\000\060\000\343' | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x5dae0 / 4)) conv=notrunc 2>/dev/null
    printf '\024\000\130\343' | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x5db68 / 4)) conv=notrunc 2>/dev/null
    printf '\000\000\240\341' | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x177b4 / 4)) conv=notrunc 2>/dev/null
    printf '\377\377\377\177' | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x15c778 / 4)) conv=notrunc 2>/dev/null
    printf '\000\000\000\000' | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x1736b8 / 4)) conv=notrunc 2>/dev/null
    printf '\000\000\000\000' | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x1736bc / 4)) conv=notrunc 2>/dev/null
    printf '\036\377\057\341' | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x5c9cc / 4)) conv=notrunc 2>/dev/null
    printf '\036\377\057\341' | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x29214 / 4)) conv=notrunc 2>/dev/null
    printf '\036\377\057\341' | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x294d0 / 4)) conv=notrunc 2>/dev/null
    # Do not stop the audio output on the standby/power transition.
    printf '\036\377\057\341' | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x287c0 / 4)) conv=notrunc 2>/dev/null
    printf '\036\377\057\341' | dd of="/proc/$pid/mem" bs=4 count=1 \
        seek=$((0x1ca9c / 4)) conv=notrunc 2>/dev/null
    echo "patched pid=$pid" >/tmp/ciapp_bootpatch.log
  else
    echo "ciapp not found" >/tmp/ciapp_bootpatch.log
  fi
) &

# Keep the audio output initialized/play-enabled across standby transitions.
(
  while true; do
    pid="$(pidof ciapp 2>/dev/null)"
    [ -n "$pid" ] || pid="$(pidof ciapp_real 2>/dev/null)"
    if [ -n "$pid" ]; then
      printf '\001\000\000\000' | dd of="/proc/$pid/mem" bs=4 count=1 \
          seek=$((0x163280 / 4)) conv=notrunc 2>/dev/null
      printf '\001\000\000\000' | dd of="/proc/$pid/mem" bs=4 count=1 \
          seek=$((0x1632f0 / 4)) conv=notrunc 2>/dev/null
      printf '\001\000\000\000' | dd of="/proc/$pid/mem" bs=4 count=1 \
          seek=$((0x16354c / 4)) conv=notrunc 2>/dev/null
      printf '\000\000\000\000' | dd of="/proc/$pid/mem" bs=4 count=1 \
          seek=$((0x1632ec / 4)) conv=notrunc 2>/dev/null
    fi
    sleep 1
  done
) &
EOF
chmod +x /etc/ciapp_early_patch.sh

cat > /etc/ciapp_wrap <<'WRAP_EOF'
#!/bin/sh
cp -f /tmp/orom/usr/bin/ciapp /tmp/ciapp_real || exit 0
# TLS connect timeout 5000 -> 0 (blocking connect, no EINPROGRESS)
printf '\000\060\000\343' >/tmp/cw
dd of=/tmp/ciapp_real bs=1 seek=$((0x4dae0)) conv=notrunc </tmp/cw 2>/dev/null
# AWVideoInput_Start retries 10 -> 100
printf '\144\000\127\343' >/tmp/cw
dd of=/tmp/ciapp_real bs=1 seek=$((0xc2ec)) conv=notrunc </tmp/cw 2>/dev/null
# cmd_server_start retries 3 -> 20
printf '\024\000\130\343' >/tmp/cw
dd of=/tmp/ciapp_real bs=1 seek=$((0x4db68)) conv=notrunc </tmp/cw 2>/dev/null
# cmd_server_set_standby / set_wow_info / set_other_data_flag -> bx lr
printf '\036\377\057\341' >/tmp/cw
dd of=/tmp/ciapp_real bs=1 seek=$((0x4c9cc)) conv=notrunc </tmp/cw 2>/dev/null
dd of=/tmp/ciapp_real bs=1 seek=$((0x19214)) conv=notrunc </tmp/cw 2>/dev/null
dd of=/tmp/ciapp_real bs=1 seek=$((0x194d0)) conv=notrunc </tmp/cw 2>/dev/null
rm -f /tmp/cw
exec /tmp/ciapp_real "$@"
WRAP_EOF
chmod +x /etc/ciapp_wrap
sync
ls -l /etc/ciapp_early_patch.sh /etc/ciapp_wrap
echo WRAPPER_TMPFS_OK
