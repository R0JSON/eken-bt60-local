# EKEN BT60 Plus — Local AIWIT/GDXP Stack

Local LAN replacement for the closed AIWIT/GDXP cloud used by OEM *white-label*
IoT door viewers (developed and tested on an **EKEN BT60 Plus**, firmware
`1.7.4/2.4.3`, build `2024-04-10`).

The stack preserves the stock camera drivers and hardware power-management
pipeline while decoupling day-to-day operation from external vendor servers:
device pairing, PIR/doorbell notifications, daily recording archive with
automatic `.ts2` → MP4 transcoding, smooth 1280×720 HEVC live preview over a
local KCP/FEC/NACK UDP relay, and Push-To-Talk (AMR-WB) voice transmission.

---

## Architecture

```text
+-----------------------------------------------------------------------------+
|                     Trusted Home Network (LAN — no internet)                |
|                                                                             |
|  +---------------+        +-------------------------------+        +------+ |
|  |  EKEN BT60+   | HTTP/S | Caddy (:80, :443, TLS proxy)  | HTTPS  |      | |
|  |  stock ciapp  |<------>|               |               |<------>| Andr.| |
|  |  /etc/hosts   |        | FastAPI (:8000) + SQLite +    | HTTP   | app  | |
|  |  ciconfig.ini |        | OSS + .ts2->MP4 (/media)      |<------>|      | |
|  |  4 RAM patches|        |               |               |        |aiwit-| |
|  |               | TLS/UDP| Command Server (:8891, :9307) | TLS    |viewer| |
|  |               |<------>|               |               |<------>|      | |
|  |               | KCP/FEC| UDP Relay (:30000-30127)      | UDP/RTP|      | |
|  |               |<------>| (video + AMR-WB talkback)     |<------>|      | |
|  +---------------+        +-------------------------------+        +------+ |
+-----------------------------------------------------------------------------+
```

---

## Repository layout

| Path | Description |
|---|---|
| `backend/` | Containerized FastAPI backend (REST API, OSS storage, `.ts2` → MP4 worker, TLS/TCP/UDP command server, KCP/FEC/NACK UDP relay, Caddy reverse proxy, camera config & patch scripts) |
| `aiwit-viewer/` | Adapted open-source Android client (local mode, `PkAes` decryption, persistent `MediaCodec` HEVC decoder, AAC-LC audio player, AMR-WB Push-To-Talk sender, native `MediaPlayer` MP4 gallery) |
| `aiwit_mitm/` | Hardware/protocol research tools: UART helper (`camera_serial.py`), runtime stay-awake patch, `mitmproxy` addon, pairing QR generator, local P2P rendezvous prototype |
| `docs/` | Minimal technical protocol notes (live preview, two-way audio, `.ts2` recordings, OTA internals) |

---

## Quick start

### 1. Local backend (Podman / Docker Compose)

```bash
cd backend
cp .env.example .env
# Edit .env and set PUBLIC_HOST / PUBLIC_IP to your LAN host IP
mkdir -p data certs

# Rootless Podman requires unprivileged binding to ports 80/443:
sudo sysctl net.ipv4.ip_unprivileged_port_start=0

podman-compose up -d --build
# or: docker compose up -d --build

curl -s http://127.0.0.1:8000/health | jq
curl -sk https://127.0.0.1/health | jq
```

> The backend service uses `network_mode: host` so the UDP relay sees the
> camera's real UDP source ports without container NAT translation.

### 2. Point the camera at the local backend (UART)

Connect a 3.3 V USB–UART adapter (`RX`, `TX`, `GND`, `115200 8N1`, no flow
control) and apply the reversible `/etc/hosts` + `/etc/ciconfig.ini` redirect:

```bash
cd backend
./scripts/point_camera.sh <LAN_BACKEND_IP>
```

Install the minimal volatile boot-time RAM patch watcher (applies 4 in-memory
patches via `/proc/<pid>/mem` without touching the read-only SquashFS rootfs):

```bash
python3 aiwit_mitm/camera_serial.py status
```

To revert the camera to factory cloud behavior, restore the backups created by
`point_camera.sh` and remove the boot hook from `/etc` (JFFS2 overlay).

### 3. Android viewer (`aiwit-viewer`, JDK 17)

```bash
cd aiwit-viewer
./gradlew --no-daemon \
  -PaiwitBaseUrl=https://<LAN_BACKEND_IP> \
  -PaiwitMediaBaseUrl=http://<LAN_BACKEND_IP>:8000/media \
  -PaiwitLocal=true -PaiwitInsecureTls=true \
  :app:assembleDebug

adb install -r app/build/outputs/apk/debug/app-debug.apk
```

See [`aiwit-viewer/LIBS_NOTICE.md`](aiwit-viewer/LIBS_NOTICE.md) for notes on
third-party native libraries bundled in the upstream viewer project.

---

## Firmware acquisition & extraction

Proprietary vendor firmware images (`dump.bin`) are **intentionally not
redistributed** in this repository (copyright compliance and to avoid shipping
device-specific credentials from the JFFS2 overlay). To reproduce the static
analysis on your own device:

1. **Read the 16 MB SPI NOR Flash** (`XMC 25QH128CHIQ`, SOIC-8) with an external
   SPI programmer (e.g., CH341A after desoldering onto a breakout board) and
   verify two consecutive reads are bit-identical:
   ```bash
   flashrom -p ch341a_spi -r dump.bin
   flashrom -p ch341a_spi -r dump2.bin
   cmp dump.bin dump2.bin && sha256sum dump.bin
   ```
2. **Extract partitions and SquashFS filesystems** recursively with `binwalk`:
   ```bash
   binwalk -Me dump.bin
   ```
3. **Verify the active `ciapp` binary** (from `rootfs2` at `0xB10000`,
   1,313,336 bytes):
   ```bash
   sha256sum _dump.bin.extracted/B10000/squashfs-root/usr/bin/ciapp
   # Expected (firmware 1.7.4/2.4.3, build 2024-04-10):
   # 99567857f19aacb5ad4685b32e127306795032bbadd3dd6d8a40b19c5e351b2e
   ```

### SPI NOR Flash partition map (16 MiB)

| Offset | Size | Partition (MTD) | Contents |
|---|---:|---|---|
| `0x000000` | 1024 KiB | `boot0` + GPT | Allwinner `eGON.BT0`, DTB, GPT header (`0xFC200`) |
| `0x100000` | 64 KiB | `misc` (`mtd1`) | A/B slot selector flags (`{0xAABBCCDD, slot}`) |
| `0x110000` | 2×128 KiB | `bootinfo` / `bootinfo2` | Device Tree Blob (slots A/B) |
| `0x150000` | 2×1408 KiB | `riscv` / `riscv2` | XuanTie E907 coprocessor ELF (slots A/B) |
| `0x410000` | 2×2304 KiB | `boot` / `boot2` | Linux kernel (`ANDROID!`, slots A/B) |
| `0x890000` | 2560 KiB | `rootfs` (`mtd8`) | SquashFS RO (slot A, 2023-08-09) |
| `0xB10000` | 2560 KiB | `rootfs2` (`mtd9`) | **Active SquashFS RO** (slot B, 2024-04-10, `/usr/bin/ciapp`) |
| `0xD90000` | 1536 KiB | `system` (`mtd10`) | SquashFS RO (`human.nb`, libs, audio prompts) |
| `0xF10000` | 128 KiB | `user` / `user2` | Factory device identifiers |
| `0xF30000` | 512 KiB | `rootfs_data` (`mtd13`) | JFFS2 RW (`overlayfs` for `/etc`) |
| `0xFB0000` | 320 KiB | `UDISK` (`mtd14`) | JFFS2 RW (`/mnt/UDISK`, config backup) |

---

## Technical documentation

- [`docs/LIVE_PREVIEW.md`](docs/LIVE_PREVIEW.md) — KCP/FEC/NACK relay transport, AES-128-CBC RTP decryption, and HEVC `MediaCodec` pipeline
- [`docs/TWO_WAY_AUDIO.md`](docs/TWO_WAY_AUDIO.md) — AAC-LC camera audio receive and AMR-WB Push-To-Talk speaker transmit
- [`docs/VIDEOS.md`](docs/VIDEOS.md) — proprietary `.ts2` container format, key lifecycle, and background MP4 conversion
- [`docs/FIRMWARE_UPDATE.md`](docs/FIRMWARE_UPDATE.md) — OTA protocol, flat CRC-32 container format, A/B slot flipping, and trust-model audit

---

## Security & usage notice

- **Isolated LAN only:** this is a research prototype. Self-signed TLS,
  disabled OSS signature validation, and unauthenticated UDP relay ports are
  intentional for local lab use. **Do not expose ports `80`, `443`, `8891`,
  `9307`, or `30000–30127` to the internet.**
- **Stock firmware weaknesses:** the stock camera firmware disables TLS
  certificate validation (`MBEDTLS_SSL_VERIFY_NONE`), accepts unsigned OTA
  packages, sends cleartext AMR-WB talkback, and exposes an unprotected root
  UART console that logs Wi-Fi credentials on boot. Keep the camera on an
  isolated IoT VLAN without internet access.
- Use strictly on your own hardware for interoperability and security research.
