"""AIWIT/GDXP response builders and camera path parsing."""

from __future__ import annotations

import re
import secrets
from datetime import datetime, timezone
from typing import Any

from .config import settings
from .models import Device, Recording


def _host() -> str:
    return settings.public_ip or settings.public_host


def cloud_config(*, compact: bool = False) -> dict[str, Any]:
    """The server map returned by CHECK_SERVER_IP / list_v2.

    The camera uses cmd_servers/tcp_servers; the Android viewer uses
    p2p_encrypt_servers/stun_servers. Both point at this backend.
    """
    host = _host()
    # ciapp stores cmd_servers[0].port verbatim in /etc/ciconfig.ini and
    # /etc/config_data.dat.  Its own ciconfig format encodes the transport in
    # the high 16 bits (2 = TLS, 1 = plain TCP), e.g. 0x0222BB for 8891/TLS.
    # Returning the plain 8888 here made the camera overwrite the correct
    # ciconfig with 8888 and then try to connect to port 0/8888.
    # TLS 8891: the camera's connect wrapper is patched to use a blocking
    # connect (timeout 0), which avoids the EINPROGRESS false failure.
    cmd_port_encoded = (2 << 16) | settings.cmd_port
    udp_port_encoded = (1 << 16) | settings.camera_cmd_port
    cmd = {
        "ip": host,
        "port": cmd_port_encoded,
        "ssl_port": 8890,
        "tls_port": settings.cmd_port,
        "udp_port": 25050,
    }
    config: dict[str, Any] = {
        "cmd_servers": [cmd],
        # ciapp parses udp_servers[].port into udp_server_port.  Use the same
        # encoded form (1 = plain TCP, 9307) so it keeps the standby channel.
        "udp_servers": [{"ip": host, "port": udp_port_encoded}],
        "tcp_servers": [{"ip": host, "port": udp_port_encoded}],
        # Local P2P rendezvous (aiwit_mitm/p2p_rendezvous.py).  The viewer
        # is built with aiwitLocal=false so libVCTP2P registers here too.
        "p2p_servers": [{"ip": host, "port": 37051}],
        "p2p_encrypt_servers": [],
        "stun_servers": [{"ip": host, "port": 3478}],
        "chat_servers": [{"ip": host, "port": 29007}],
        # The camera's URL parser rejects http://host without an explicit port.
        "push_servers": [f"http://{host}:80"],
        "push_servers_https": ["https://push.gdxp.com"],
        "reverse_proxy_servers": [
            {"cmd_port": 9007, "ip": host, "stream_port": 9008}
        ],
        "oss_setting": {
            "ossFromId": 1,
            "endpoint": "http://oss-eu-west-1.aliyuncs.com",
            "bucket": "britain",
        },
        "oss_setting_v2": {
            "ossFromId": settings.oss_from_id,
            "endpoint": settings.oss_endpoint,
            "bucket": settings.oss_bucket,
        },
        "enable_encryption": 0,
        "enable_encryption2": 0,
        "enable_tls_encryption": 0,
        # The UDP standby path uses plain JSON; the TCP standby path is
        # binary/encrypted by the vendor HZCrypt codec.  Keep the camera on
        # UDP so the local backend can send the wake datagram.
        "heartbeat_protocol": "udp",
        # Keeping this off means the camera sends plain JSON on the cmd
        # channel; our asyncio server parses that directly.
        "heartbeat_xor_encryption": 0,
        "is_test": 0,
        "iso_code": settings.iso_code,
        # Bench camera runs on mains power: do not let the idle timer put the
        # SoC/MCU to sleep while a live preview is being tested.
        "sleep_interval": 86400,
        "timezone": settings.timezone,
        "current_time": int(datetime.now(timezone.utc).timestamp()),
        "local_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if compact:
        config.pop("current_time", None)
        config.pop("local_time", None)
    return config


def qr_register_response() -> list[dict[str, Any]]:
    """The `content` list expected by DEV_REGISTER_QR."""
    host = _host()
    return [
        {
            "ip": host,
            "port": 8888,
            "udp_servers": [{"ip": host, "port": 25050}],
            "oss_setting": {
                "ossFromId": 1,
                "endpoint": "http://oss-eu-west-1.aliyuncs.com",
                "bucket": "britain",
            },
            "oss_setting_v2": {
                "ossFromId": settings.oss_from_id,
                "endpoint": settings.oss_endpoint,
                "bucket": settings.oss_bucket,
            },
            "p2p_servers": [],
            "timezone": settings.timezone,
        }
    ]


def oss_config_response() -> list[dict[str, Any]]:
    return [
        {
            "bucket": settings.oss_bucket,
            "endpoint": settings.oss_endpoint,
            "ossFromId": settings.oss_from_id,
        }
    ]


def sts_token_response(oss_from_id: int | None = None) -> dict[str, Any]:
    return {
        "AccessKeyId": "LTAI" + secrets.token_hex(8).upper(),
        "AccessKeySecret": secrets.token_hex(16),
        "Expiration": "2035-01-01T00:00:00Z",
        "SecurityToken": secrets.token_hex(24),
        "OssFromId": oss_from_id or settings.oss_from_id,
    }


def device_to_dict(device: Device) -> dict[str, Any]:
    online = False
    if device.last_seen is not None:
        last = device.last_seen
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        online = (datetime.now(timezone.utc) - last).total_seconds() < 90
    return {
        "device_sn": device.sn,
        "udid": device.udid or device.sn,
        "name": device.name,
        "oem": device.oem,
        "mac": device.mac,
        "firmware_ver": device.firmware_ver,
        "battery_level": device.battery_level,
        "timezone": device.timezone,
        "cloud_service": device.cloud_service,
        "state": 1 if online else 0,
        "ossFromId": device.oss_from_id,
        "endpoint": device.endpoint,
        "bucket": device.bucket,
    }


def recording_to_dict(rec: Recording, device: Device) -> dict[str, Any]:
    return {
        "deviceSn": device.sn,
        "deviceName": device.name,
        "fileName": rec.file_name,
        "ossFromId": rec.oss_from_id,
        "length": rec.length,
        "type": rec.type,
        "duration": rec.duration,
        "pk": rec.pk,
        "bucket": rec.bucket,
        "endpoint": rec.endpoint,
        "time": rec.time,
    }


_UDID_RE = re.compile(r"EKDB_[0-9A-Fa-f-]{8,}")
_TS14_RE = re.compile(r"(\d{14})")
_TS_RE = re.compile(r"(\d{8})/(\d{6})")


def extract_udid(parts: list[str], query: dict[str, str] | None = None) -> str:
    for part in parts:
        match = _UDID_RE.search(part)
        if match:
            return match.group(0)
    if query:
        for value in query.values():
            match = _UDID_RE.search(value)
            if match:
                return match.group(0)
    return ""


def find_pairing_key(parts: list[str], query: dict[str, str] | None = None,
                     candidates: set[str] | None = None) -> str:
    candidates = candidates or set()
    for part in parts:
        if part in candidates:
            return part
    if query:
        for value in query.values():
            if value in candidates:
                return value
    return ""


def recording_time_from_name(file_name: str) -> str:
    # Vendor naming: .../YYYYMMDD/YYYYMMDDHHMMSS.ts2
    for match in reversed(list(_TS14_RE.finditer(file_name))):
        stamp = match.group(1)
        try:
            return (
                f"{stamp[0:4]}-{stamp[4:6]}-{stamp[6:8]} "
                f"{stamp[8:10]}:{stamp[10:12]}:{stamp[12:14]}"
            )
        except (ValueError, IndexError):
            continue
    match = _TS_RE.search(file_name)
    if match:
        date, time_part = match.groups()
        return (
            f"{date[0:4]}-{date[4:6]}-{date[6:8]} "
            f"{time_part[0:2]}:{time_part[2:4]}:{time_part[4:6]}"
        )
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
