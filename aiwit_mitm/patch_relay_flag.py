#!/usr/bin/env python3
"""Temporarily force ciapp's relay/KCP sender on after 131090.

This is a bench diagnostic for Path B.  The proper trigger is the 131090
`peer` branch, but the runtime key table at 0x166b60 is zero on this build.
This helper watches the UART for `cmd_server_msg_proc[131090]` and then:

  * sets DAT_0016980c = 1 (rtp_send_enable_set),
  * sets the video/audio sender relay flag at +0x4044.

The writes only affect the running process and disappear on reboot.
"""

from __future__ import annotations

import argparse
import sys
import time

import serial

STAY = r"""i=0
while [ $i -lt 25 ]; do
  P=$(pidof ciapp)
  if [ -n "$P" ]; then
    for A in $((0x5c9cc)) $((0x29214)) $((0x29304)) $((0x293ac)) $((0x29358)); do
      printf '\036\377\057\341' | dd of=/proc/$P/mem bs=4 count=1 seek=$((A/4)) conv=notrunc 2>/dev/null
    done
    printf '\000\000\000\000' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x1736b8/4)) conv=notrunc 2>/dev/null
    printf '\000\000\000\000' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x1736bc/4)) conv=notrunc 2>/dev/null
    echo STAYPATCHED
    break
  fi
  i=$((i+1))
  sleep 0.2
done
"""

PATCH = r"""P=$(pidof ciapp)
echo KEYBUF
dd if=/proc/$P/mem bs=1 skip=$((0x166b60)) count=128 2>/dev/null | hexdump -C
V=$(dd if=/proc/$P/mem bs=1 skip=$((0x169814)) count=4 2>/dev/null | hexdump -v -e '1/4 "%u"')
A=$(dd if=/proc/$P/mem bs=1 skip=$((0x169818)) count=4 2>/dev/null | hexdump -v -e '1/4 "%u"')
echo RELAYPTR video=$V audio=$A
if [ "$V" != "0" ]; then
  printf '\001' | dd of=/proc/$P/mem bs=1 seek=$((V+0x4044)) count=1 conv=notrunc 2>/dev/null
fi
if [ "$A" != "0" ]; then
  printf '\001' | dd of=/proc/$P/mem bs=1 seek=$((A+0x4044)) count=1 conv=notrunc 2>/dev/null
fi
printf '\001\000\000\000' | dd of=/proc/$P/mem bs=1 seek=$((0x16980c)) count=4 conv=notrunc 2>/dev/null
# Live RTP call site: video_input_cb0 uses FUN_0003a914(6) = H.265.
# Switch only the RTP sender to H.264 (5), which the viewer's EZMediaUtils
# decoder supports.  The .ts2 recording path keeps its original codec.
printf '\005\000\240\343' | dd of=/proc/$P/mem bs=4 count=1 seek=$((0x28298/4)) conv=notrunc 2>/dev/null
echo RELAYPATCHED
"""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("seconds", nargs="?", type=float, default=900.0)
    parser.add_argument("--port", default="/dev/ttyUSB0")
    parser.add_argument("--baud", type=int, default=115200)
    args = parser.parse_args()

    ser = serial.Serial(args.port, args.baud, timeout=0.5)
    # Do not assert DTR/RTS: on the BT60 they are wired to the SoC reset.
    ser.dtr = False
    ser.rts = False
    raw = open("/tmp/opencode/uart_raw.log", "ab", buffering=0)
    deadline = time.time() + args.seconds
    tail = b""
    patched = False
    stay_patched = False
    print(f"[*] watching {args.port} for 131090", flush=True)
    try:
        while time.time() < deadline:
            chunk = ser.read(4096)
            if not chunk:
                continue
            raw.write(chunk)
            tail = (tail + chunk)[-20000:]
            if not stay_patched and (
                b"WAKEUP_TYPE_PIR" in chunk or b"wakeup_type: 2" in chunk
            ):
                stay_patched = True
                print("[+] PIR boot seen; applying stay-awake patch", flush=True)
                ser.write((STAY + "\n").encode())
                ser.flush()
            if b"STAYPATCHED" in tail:
                print("[+] stay-awake patch applied", flush=True)
                tail = tail.replace(b"STAYPATCHED", b"STAY_DONE")
            if not patched and b"cmd_server_msg_proc[131090]" in tail:
                patched = True
                print("[+] 131090 seen; patching relay flags", flush=True)
                ser.write((PATCH + "\n").encode())
                ser.flush()
            if b"RELAYPATCHED" in tail:
                start = tail.find(b"RELAYPTR")
                print(tail[start:].decode("utf-8", "replace"), flush=True)
                return 0
    finally:
        raw.close()
        ser.close()
    print("[-] timeout", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
