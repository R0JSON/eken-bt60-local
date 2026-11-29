cat > /etc/ciapp_watch2.sh <<'W2EOF'
#!/bin/sh
while true; do
  P=""
  for d in /proc/[0-9]*; do
    e=$(readlink $d/exe 2>/dev/null)
    case "$e" in
      *ciapp*) P=${d#/proc/}; break;;
    esac
  done
  if [ -n "$P" ]; then
    printf '\000\000\240\341' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x170b4/4)) conv=notrunc 2>/dev/null
    printf '\000\000\240\341' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x26f98/4)) conv=notrunc 2>/dev/null
    printf '\356\377\377\352' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x26fdc/4)) conv=notrunc 2>/dev/null
    printf '\062' | dd of=/proc/$P/mem bs=1 seek=$((0xfd43f)) conv=notrunc 2>/dev/null
    printf '\062' | dd of=/proc/$P/mem bs=1 seek=$((0xfd527)) conv=notrunc 2>/dev/null
    printf '\001\000\000\000' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x15c764/4)) conv=notrunc 2>/dev/null
    printf '\036\377\057\341' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x1ca9c/4)) conv=notrunc 2>/dev/null
    printf '\036\377\057\341' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x287c0/4)) conv=notrunc 2>/dev/null
    printf '\001\040\240\343' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x23efc/4)) conv=notrunc 2>/dev/null
    printf '\036\377\057\341' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x29214/4)) conv=notrunc 2>/dev/null
    printf '\036\377\057\341' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x294d0/4)) conv=notrunc 2>/dev/null
    printf '\036\377\057\341' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x29304/4)) conv=notrunc 2>/dev/null
    printf '\036\377\057\341' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x293ac/4)) conv=notrunc 2>/dev/null
    printf '\036\377\057\341' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x29358/4)) conv=notrunc 2>/dev/null
    printf '\036\377\057\341' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x5c9cc/4)) conv=notrunc 2>/dev/null
    printf '\000\000\240\341' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x177b4/4)) conv=notrunc 2>/dev/null
    printf '\000\000\240\341' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x2aa08/4)) conv=notrunc 2>/dev/null
    printf '\024\000\130\343' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x5db68/4)) conv=notrunc 2>/dev/null
    printf '\377\377\377\177' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x15c778/4)) conv=notrunc 2>/dev/null
    printf '\000\000\000\000' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x1736b8/4)) conv=notrunc 2>/dev/null
    printf '\000\000\000\000' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x1736bc/4)) conv=notrunc 2>/dev/null
    printf '\001\000\000\000' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x163550/4)) conv=notrunc 2>/dev/null
    printf '\001\000\000\000' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x16354c/4)) conv=notrunc 2>/dev/null
    printf '\001\000\000\000' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x1632f0/4)) conv=notrunc 2>/dev/null
    printf '\000\000\000\000' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x1632ec/4)) conv=notrunc 2>/dev/null
    /etc/micctl set "MIC2 Switch" 1 2>/dev/null
    /etc/micctl set "MIC2 gain volume" 31 2>/dev/null
  fi
  usleep 10000
done
W2EOF
sed -i '/^$/d' /etc/ciapp_watch2.sh
chmod +x /etc/ciapp_watch2.sh
sh -n /etc/ciapp_watch2.sh
echo W2OK
