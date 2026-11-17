#!/usr/bin/env python3
"""Generate an AIWIT / Kemo Pro pairing QR code for the EKEN BT60 Plus.

The camera's QR mode (qrcode_run -> common_i_qrcode_parse) expects exactly
six newline-terminated fields in this order:

    server
    ssid
    password
    qrKey
    language
    timezone          # hours, float, e.g. 1.0

This is the same payload the Android app puts into the QR shown by
QRCodeToDoorbell (server = https://api.v2.gdxp.com/).

Examples:
    # Ask for the Wi-Fi password interactively (recommended)
    ./make_pairing_qr.py --ssid FunBox2-DB52

    # Read the password from stdin (keeps it out of shell history)
    printf '%s' "$WIFI_PASSWORD" | ./make_pairing_qr.py --ssid FunBox2-DB52 \
        --password-stdin --out /tmp/opencode/pairing_qr.png

    # Full pairing: use the qrKey returned by POST /device_register
    ./make_pairing_qr.py --ssid MyWiFi --password-stdin \
        --qr-key '<qrKey from app>'

The generated PNG contains the Wi-Fi password. Treat it as a secret.
"""

from __future__ import annotations

import argparse
import getpass
import os
import shutil
import subprocess
import sys
import tempfile
import time


DEFAULT_SERVER = "https://api.v2.gdxp.com/"


def active_ssid() -> str:
    """Return the SSID of the active NetworkManager Wi-Fi connection."""
    try:
        out = subprocess.check_output(
            ["nmcli", "-t", "-f", "active,ssid", "dev", "wifi"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return ""
    for line in out.splitlines():
        active, _, ssid = line.partition(":")
        if active == "yes":
            # nmcli escapes ':' and '\' in terse mode
            return ssid.replace("\\:", ":").replace("\\\\", "\\")
    return ""


def local_timezone_hours() -> float:
    """Local UTC offset in hours, like the app's C15188o.m42311u()."""
    return time.localtime().tm_gmtoff / 3600.0


def build_payload(server: str, ssid: str, password: str, qr_key: str,
                  language: str, timezone: str) -> bytes:
    for name, value in (
        ("server", server),
        ("ssid", ssid),
        ("password", password),
        ("qrKey", qr_key),
        ("language", language),
        ("timezone", timezone),
    ):
        if "\n" in value or "\r" in value:
            raise SystemExit(f"{name} must not contain a newline")
        if "\x00" in value:
            raise SystemExit(f"{name} must not contain NUL")

    if not (server.startswith("http://") or server.startswith("https://")):
        raise SystemExit("server must start with http:// or https://")

    if len(ssid.encode()) > 32:
        raise SystemExit("ssid is longer than 32 bytes")
    if len(password.encode()) > 63:
        raise SystemExit("password is longer than 63 bytes")
    if len(server.encode()) > 127:
        raise SystemExit("server is longer than 127 bytes")
    if len(qr_key.encode()) > 127:
        raise SystemExit("qrKey is longer than 127 bytes")

    # The firmware uses strchr(..., '\n') for every field, including the
    # last one, so the payload must end with a newline.
    return ("\n".join((server, ssid, password, qr_key, language,
                       timezone)) + "\n").encode()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate an AIWIT/Kemo Pro pairing QR (EKEN BT60 Plus).")
    parser.add_argument("--ssid", default=active_ssid(),
                        help="Wi-Fi SSID (default: active NetworkManager SSID)")
    parser.add_argument("--password",
                        help="Wi-Fi password (prefer --password-stdin)")
    parser.add_argument("--password-stdin", action="store_true",
                        help="read the Wi-Fi password from stdin")
    parser.add_argument("--qr-key", default="TEST-QR-KEY",
                        help="qrKey from POST /device_register "
                             "(default: TEST-QR-KEY; enough to leave QR mode, "
                             "not enough for cloud registration)")
    parser.add_argument("--server", default=DEFAULT_SERVER,
                        help=f"cloud base URL (default: {DEFAULT_SERVER})")
    parser.add_argument("--language", default="en",
                        help="language field (default: en)")
    parser.add_argument("--timezone", default=None,
                        help="UTC offset in hours (default: local offset)")
    parser.add_argument("--out", default="pairing_qr.png",
                        help="output PNG path (default: pairing_qr.png)")
    parser.add_argument("--svg", action="store_true",
                        help="also write an SVG next to the PNG")
    parser.add_argument("--show", action="store_true",
                        help="also print the QR to the terminal (UTF8)")
    args = parser.parse_args()

    if not args.ssid:
        parser.error("no active Wi-Fi SSID found; pass --ssid")

    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    elif args.password is not None:
        password = args.password
    else:
        password = getpass.getpass("Wi-Fi password: ")

    if shutil.which("qrencode") is None:
        print("error: qrencode is not installed", file=sys.stderr)
        return 1

    timezone = args.timezone
    if timezone is None:
        timezone = f"{local_timezone_hours():.1f}"

    payload = build_payload(args.server, args.ssid, password, args.qr_key,
                            args.language, timezone)

    out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)

    # qrencode has no stdin input; keep the payload in a 0600 temp file so
    # the Wi-Fi password does not appear in argv (ps) or shell history.
    fd, payload_path = tempfile.mkstemp(prefix="aiwit_qr_", suffix=".txt")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)

        cmd = ["qrencode", "-r", payload_path, "-o", out, "-s", "12",
               "-m", "4", "-l", "M", "-t", "PNG"]
        subprocess.run(cmd, check=True)
        os.chmod(out, 0o600)

        if args.svg:
            svg = os.path.splitext(out)[0] + ".svg"
            subprocess.run(["qrencode", "-r", payload_path, "-o", svg,
                            "-s", "12", "-m", "4", "-l", "M", "-t", "SVG"],
                           check=True)
            os.chmod(svg, 0o600)

        if args.show:
            subprocess.run(["qrencode", "-r", payload_path, "-t", "UTF8",
                            "-m", "2"], check=True)
    finally:
        try:
            os.unlink(payload_path)
        except FileNotFoundError:
            pass

    print(f"QR:       {out}")
    print(f"server:   {args.server}")
    print(f"ssid:     {args.ssid}")
    print(f"password: {'*' * len(password)} ({len(password)} chars)")
    print(f"qrKey:    {args.qr_key}")
    print(f"language: {args.language}")
    print(f"timezone: {timezone}")
    print()
    print("Note: this PNG contains the Wi-Fi password; do not share it.")
    if args.qr_key == "TEST-QR-KEY":
        print("Note: qrKey is a test value. The camera should leave QR mode "
              "and join Wi-Fi, but cloud registration will fail. For full "
              "pairing use the qrKey returned by POST /device_register "
              "(the app shows it inside its own QR).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
