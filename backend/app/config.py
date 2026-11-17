"""Runtime configuration for the local AIWIT camera backend."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    return os.getenv(name, default)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    # Addresses returned to the camera / app. PUBLIC_HOST must be reachable
    # from the camera's Wi-Fi network.
    public_host: str = field(default_factory=lambda: _env("PUBLIC_HOST", "127.0.0.1"))
    public_ip: str = field(default_factory=lambda: _env("PUBLIC_IP", _env("PUBLIC_HOST", "127.0.0.1")))
    # LAN address of the camera, used by the UDP relay to forward the viewer's
    # NAT-punch/sync packet back to the camera's RTP socket.
    camera_ip: str = field(default_factory=lambda: _env("CAMERA_IP", ""))

    # HTTP(S) API is served by Caddy on 80/443; this is the internal uvicorn.
    api_port: int = 8000

    # Command server. 8891 = app/cmd channel, 9307 = camera tcp_servers.
    cmd_port: int = field(default_factory=lambda: _env_int("CMD_PORT", 8891))
    camera_cmd_port: int = field(default_factory=lambda: _env_int("CAMERA_CMD_PORT", 9307))

    # UDP relay range exposed by compose. Each live session uses two ports:
    # video and speak. 64 sessions -> 128 ports.
    udp_base: int = field(default_factory=lambda: _env_int("UDP_BASE", 30000))
    udp_count: int = field(default_factory=lambda: _env_int("UDP_COUNT", 128))

    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", "/data")))
    oss_dir: Path = field(default_factory=lambda: Path(_env("OSS_DIR", "/data/oss")))
    db_url: str = field(
        default_factory=lambda: _env("DB_URL", "sqlite:////data/aiwit.db")
    )

    tls_cert: Path = field(default_factory=lambda: Path(_env("TLS_CERT", "/certs/cert.pem")))
    tls_key: Path = field(default_factory=lambda: Path(_env("TLS_KEY", "/certs/key.pem")))

    timezone: str = field(default_factory=lambda: _env("TIMEZONE", "Europe/Warsaw"))
    iso_code: str = field(default_factory=lambda: _env("ISO_CODE", "pl"))

    seed_user: str = field(default_factory=lambda: _env("SEED_USER", "admin"))
    seed_password: str = field(default_factory=lambda: _env("SEED_PASSWORD", "admin"))

    oss_bucket: str = field(default_factory=lambda: _env("OSS_BUCKET", "de1-aiwit"))
    oss_file_push_bucket: str = field(
        default_factory=lambda: _env("OSS_FILE_PUSH_BUCKET", "de1-aiwit-file-push")
    )
    oss_endpoint: str = field(
        default_factory=lambda: _env("OSS_ENDPOINT", "http://oss-eu-central-1.aliyuncs.com")
    )
    oss_from_id: int = field(default_factory=lambda: _env_int("OSS_FROM_ID", 9))

    session_ttl_seconds: int = field(
        default_factory=lambda: _env_int("SESSION_TTL_SECONDS", 30 * 24 * 3600)
    )
    pairing_ttl_seconds: int = field(
        default_factory=lambda: _env_int("PAIRING_TTL_SECONDS", 900)
    )

    @property
    def database_path(self) -> Path:
        return self.data_dir / "aiwit.db"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.oss_dir.mkdir(parents=True, exist_ok=True)


settings = Settings()
