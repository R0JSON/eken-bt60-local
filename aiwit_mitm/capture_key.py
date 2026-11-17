#!/usr/bin/env python3
"""Capture ciapp's runtime 131090 key buffer over the camera UART.

The key strings used by ciapp's 131090 handler are stored in .bss at
0x166b60 in the B10000 build.  Static dumps show zero while the camera is in
standby, so this helper waits for `cmd_server_msg_proc[131090]` and dumps the
buffer repeatedly while the camera is awake.

Usage:
    python3 aiwit_mitm/capture_key.py [seconds]
"""

from __future__ import annotations

import argparse
import sys
import time

import serial


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("seconds", nargs="?", type=float, default=900.0)
    parser.add_argument("--port", default="/dev/ttyUSB0")
    parser.add_argument("--baud", type=int, default=115200)
    args = parser.parse_args()

    try:
        ser = serial.Serial(args.port, args.baud, timeout=0.5)
        # Do not assert DTR/RTS: on the BT60 they are wired to the SoC reset.
        ser.dtr = False
        ser.rts = False
    except serial.SerialException as exc:
        print(f"[-] open {args.port}: {exc}", file=sys.stderr)
        return 1

    deadline = time.time() + args.seconds
    armed = True
    tail = b""
    print(f"[*] watching {args.port} for 131090", flush=True)
    try:
        while time.time() < deadline:
            chunk = ser.read(4096)
            if not chunk:
                continue
            tail = (tail + chunk)[-20000:]
            if armed and b"cmd_server_msg_proc[131090]" in tail:
                armed = False
                print("[+] 131090 seen; dumping 0x166b60", flush=True)
                time.sleep(0.1)
                command = (
                    "echo KEYSTART\n"
                    "P=$(pidof ciapp)\n"
                    "i=0\n"
                    "while [ $i -lt 25 ]; do\n"
                    "  echo K$i\n"
                    "  dd if=/proc/$P/mem bs=1 skip=$((0x166b60)) count=128 "
                    "2>/dev/null | hexdump -C\n"
                    "  i=$((i+1))\n"
                    "  sleep 0.2\n"
                    "done\n"
                    "echo KEYEND\n"
                )
                ser.write(command.encode())
                ser.flush()
            if b"KEYSTART" in tail and b"KEYEND" in tail:
                start = tail.find(b"KEYSTART")
                end = tail.find(b"KEYEND", start)
                print(tail[start:end + len(b"KEYEND")].decode("utf-8", "replace"),
                      flush=True)
                return 0
    finally:
        ser.close()
    print("[-] timeout", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
