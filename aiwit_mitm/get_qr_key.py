#!/usr/bin/env python3
"""Obtain an AIWIT/Kemo Pro `qrKey` for camera pairing.

Two modes:

  * login mode (default):
      POST /app_group/login -> content.session_id
      POST /device_register -> content.qrKey

  * existing-session mode:
      ./get_qr_key.py --session-id '<session_id>' ...
      only POST /device_register is sent.

The returned qrKey is line 4 of the camera's pairing QR. Use
make_pairing_qr.py to turn it into an image.

Every call and its full JSON response are appended to a JSONL record file
(default: qr_key_records.jsonl). Pass --record '' to disable recording.
Passwords and signatures are redacted unless --record-secrets is used.

Examples:
    ./get_qr_key.py --username user@example.com
    ./get_qr_key.py --username user@example.com --password-stdin
    ./get_qr_key.py --session-id 'abc123...' --app-sn 'APK_...'
    ./get_qr_key.py --session-id 'abc123...' --record my_run.jsonl
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path


BASE = "https://api.v2.gdxp.com"
LOGIN_URL = BASE + "/app_group/login"
REGISTER_URL = BASE + "/device_register"
SALT = "EKDB_ni&Hb&Zt&zz^7qn9"
DEFAULT_RECORD = "qr_key_records.jsonl"

SECRET_FIELDS = {"password", "sign"}


def redact(name: str, value: str, record_secrets: bool) -> str:
    if record_secrets:
        return value
    if name in SECRET_FIELDS:
        return "***"
    if name in ("session_id", "sessionId") and len(value) > 8:
        return "***" + value[-8:]
    return value


def record_call(path: str, kind: str, url: str, status: int | None,
                fields: dict[str, str], response: dict | None,
                raw: bytes, record_secrets: bool) -> None:
    if not path:
        return
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "kind": kind,
        "url": url,
        "status": status,
        "request": {k: redact(k, str(v), record_secrets)
                    for k, v in fields.items()},
        "response": response,
        "response_raw": raw.decode("utf-8", "replace"),
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    os.chmod(target, 0o600)


def post_form(url: str, fields: dict[str, str], *, kind: str,
              record: str, record_secrets: bool) -> dict:
    data = urllib.parse.urlencode(fields).encode()
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "okhttp/4.12.0",
        },
        method="POST",
    )

    status: int | None = None
    raw = b""
    parsed: dict | None = None
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status = response.status
            raw = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read()
        record_call(record, kind, url, status, fields, None, raw,
                    record_secrets)
        raise SystemExit(f"{url} HTTP {status}: "
                         f"{raw.decode('utf-8', 'replace')[:500]}")
    except urllib.error.URLError as exc:
        record_call(record, kind, url, status, fields, None, raw,
                    record_secrets)
        raise SystemExit(f"{url} failed: {exc}")

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        record_call(record, kind, url, status, fields, None, raw,
                    record_secrets)
        raise SystemExit(f"non-JSON response from {url}: {raw[:300]!r}")

    record_call(record, kind, url, status, fields, parsed, raw,
                record_secrets)
    return parsed


def md5_hex(value: str) -> str:
    return hashlib.md5(value.encode()).hexdigest()


def content_of(result: dict, url: str) -> dict:
    content = result.get("content")
    if not isinstance(content, dict):
        raise SystemExit(f"{url} failed: {json.dumps(result, ensure_ascii=False)}")
    return content


def local_timezone_id() -> str:
    """IANA timezone id, like Android's TimeZone.getDefault().getID()."""
    try:
        parts = Path("/etc/localtime").resolve().parts
        if "zoneinfo" in parts:
            return "/".join(parts[parts.index("zoneinfo") + 1:])
    except OSError:
        pass
    return os.environ.get("TZ") or "Europe/Warsaw"


def java_urlencode(value: str) -> str:
    """Java URLEncoder.encode(value, "UTF-8") approximation."""
    return urllib.parse.quote_plus(value, safe=".-*_").replace("~", "%7E")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Request a pairing qrKey using a session_id or login.")
    parser.add_argument("--session-id",
                        help="existing AIWIT session_id; skips login")
    parser.add_argument("--username",
                        help="AIWIT/Kemo Pro account e-mail or username "
                             "(required unless --session-id is given)")
    parser.add_argument("--password",
                        help="account password (prefer --password-stdin)")
    parser.add_argument("--password-stdin", action="store_true",
                        help="read the account password from stdin")
    parser.add_argument("--app-sn", default=None,
                        help="app installation id, APK_<uuid> "
                             "(default: random APK_<uuid>)")
    parser.add_argument("--device-name", default="Camera",
                        help="deviceName sent to /device_register")
    parser.add_argument("--lat", default="0",
                        help="latitude (default: 0)")
    parser.add_argument("--lng", default="0",
                        help="longitude (default: 0)")
    parser.add_argument("--timezone", default=None,
                        help="tz database id (default: local, e.g. Europe/Warsaw)")
    parser.add_argument("--record", default=DEFAULT_RECORD,
                        help=f"JSONL file for requests/responses "
                             f"(default: {DEFAULT_RECORD}; '' disables)")
    parser.add_argument("--record-secrets", action="store_true",
                        help="do not redact password/sign/session_id in records")
    args = parser.parse_args()

    if not args.session_id and not args.username:
        parser.error("pass --session-id, or --username to log in")

    app_sn = args.app_sn or ("APK_" + str(uuid.uuid4()))

    if args.timezone:
        timezone = args.timezone
    else:
        timezone = local_timezone_id()

    session_id = args.session_id
    if not session_id:
        if args.password_stdin:
            password = sys.stdin.readline().rstrip("\r\n")
        elif args.password is not None:
            password = args.password
        else:
            password = getpass.getpass("AIWIT account password: ")

        sign = md5_hex(args.username + "/" + password + SALT)
        # The app URL-encodes username/password itself, then OkHttp encodes
        # the form again; replicate that double encoding.
        login = post_form(LOGIN_URL, {
            "username": java_urlencode(args.username),
            "password": java_urlencode(password),
            "pushToken": "pushToken",
            "sign": sign,
            "appSn": app_sn,
        }, kind="login", record=args.record,
            record_secrets=args.record_secrets)
        session_id = content_of(login, LOGIN_URL).get("session_id")
        if not session_id:
            raise SystemExit(f"login returned no session_id: "
                             f"{json.dumps(login, ensure_ascii=False)}")

    print(f"session_id: {session_id}")
    print(f"appSn:      {app_sn}")

    register = post_form(REGISTER_URL, {
        # /device_register uses camelCase "sessionId", unlike most endpoints
        # which use "session_id".
        "sessionId": session_id,
        "appSn": app_sn,
        "deviceName": args.device_name,
        "lat": args.lat,
        "lng": args.lng,
        "timezone": timezone,
    }, kind="device_register", record=args.record,
        record_secrets=args.record_secrets)

    qr_key = content_of(register, REGISTER_URL).get("qrKey")
    if not qr_key:
        raise SystemExit(f"device_register returned no qrKey: "
                         f"{json.dumps(register, ensure_ascii=False)}")

    print(f"qrKey:      {qr_key}")
    if args.record:
        print(f"record:     {os.path.abspath(args.record)}")
    print()
    print("Next:")
    print(f"  ./make_pairing_qr.py --ssid '<SSID>' --password-stdin "
          f"--qr-key '{qr_key}'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
