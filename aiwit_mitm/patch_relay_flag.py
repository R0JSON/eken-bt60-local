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
    print(f"[*] watching {args.port} for 131090", flush=True)
    try:
        while time.time() < deadline:
            chunk = ser.read(4096)
            if not chunk:
                continue
            raw.write(chunk)
            tail = (tail + chunk)[-20000:]
            if b"WAKEUP_TYPE_PIR" in chunk:
                print("[+] PIR boot seen", flush=True)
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
