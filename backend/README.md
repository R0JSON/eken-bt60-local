# AIWIT local backend

A Python replacement for the AIWIT/GDXP cloud used by the EKEN BT60 Plus
doorbell (`com.eken.aiwit` / Kemo Pro) and the `aiwit-viewer` Android client.

It implements the parts of the vendor cloud needed to keep one camera fully
local:

- REST API used by the Android app and by `ciapp` (`app_group/login`,
  `device_register`, `device_check`, `device_wifi_register_v2`, ...)
- fake Alibaba OSS for camera JPEG/TS2 uploads and viewer downloads
- TLS command server (`app-login`, `wakeup`, `preview-start`,
  `fast-streaming`, heartbeats)
- UDP relay for the camera's cloud video path
- SQLite storage of users, devices, pairing keys, recordings and PIR events

The protocol was reconstructed from:

- `mobile_app/aiwit-viewer` (`AiwitClient.kt`, `CloudMessagingClient.kt`,
  `LiveSession.kt`, `PROGRESS_LOG.md`)
- decompiled `com.eken.aiwit` 3.5.7 and `ciapp` strings/functions
- `aiwit_mitm/results/aiwit_mitm/capture.pcap` + `sslkeys.log` +
  `flows.jsonl`

## Quick start

```bash
cd backend
cp .env.example .env
$EDITOR .env          # set PUBLIC_HOST to the laptop's LAN IP
mkdir -p data certs

# rootless podman needs low ports allowed:
sudo sysctl net.ipv4.ip_unprivileged_port_start=0

podman-compose up -d --build
# or: docker compose up -d --build
```

Check:

```bash
curl -s http://127.0.0.1:8000/health | jq
curl -sk https://127.0.0.1/health | jq
```

The first start generates `certs/cert.pem` and `certs/key.pem`. The camera
does not verify certificates (`MBEDTLS_SSL_VERIFY_NONE`), so a self-signed
cert is fine.

## Point the camera at the backend

The simplest way is the helper script, which uploads the hosts patch over UART
and applies it on the camera:

```bash
cd /home/keker2/Projects/praca_inzynierska/backend
./scripts/point_camera.sh 10.209.203.201
```

Close `picocom`/`minicom` first. The script writes an idempotent block to the
camera's persistent `/etc/hosts`, so it survives reboots:

```text
# BEGIN AIWIT LOCAL BACKEND
10.209.203.201 api.v2.gdxp.com
10.209.203.201 push.gdxp.com
10.209.203.201 de1-aiwit.oss-eu-central-1.aliyuncs.com
10.209.203.201 de1-aiwit-file-push.oss-eu-central-1.aliyuncs.com
...
# END AIWIT LOCAL BACKEND
```

Useful modes:

```bash
./scripts/point_camera.sh --print
./scripts/point_camera.sh --remove
```

The IP can also come from `PUBLIC_HOST` in `.env`:

```bash
./scripts/point_camera.sh
```

The camera resolves the vendor hostnames with musl's resolver, which checks
`/etc/hosts` before DNS. The `/etc` partition is a separate persistent ext4
filesystem on this firmware.

If you prefer to run the on-camera script manually, use the UART root shell:

```sh
sh /tmp/camera_point_backend.sh 10.209.203.201
```

Alternatively set the QR `server` field to `https://<PUBLIC_HOST>/`; the
backend's config responses still point OSS/push at the vendor hostnames, so
`/etc/hosts` is the most predictable setup.

For the Android viewer, either add the same hosts entries on a rooted phone,
use a local DNS server, or change `AiwitClient.BASE` to `https://<PUBLIC_HOST>`
and trust the generated certificate. The camera itself does not need the CA.

## Pairing a camera

1. Log in to the backend to create a session:

```bash
curl -sk -X POST https://127.0.0.1/app_group/login \
  -d 'username=admin' -d 'password=admin' \
  -d 'appSn=APK_00000000-0000-0000-0000-000000000000' | jq
```

2. Request a pairing key:

```bash
curl -sk -X POST https://127.0.0.1/device_register \
  -d 'sessionId=<session_id>' \
  -d 'appSn=APK_00000000-0000-0000-0000-000000000000' \
  -d 'deviceName=Camera' -d 'lat=0' -d 'lng=0' \
  -d 'timezone=Europe/Warsaw' | jq
```

3. Generate the camera QR with the returned `qrKey`:

```bash
cd ../aiwit_mitm
./make_pairing_qr.py \
  --ssid '<WiFi>' --password-stdin \
  --qr-key '<qrKey>' \
  --server 'https://api.v2.gdxp.com/' \
  --out /tmp/opencode/aiwit_pairing_qr.png
```

4. Scan it with the camera. The camera calls
   `/device_wifi_register_v2/...`, the backend binds the UDID and returns the
   server map. The camera then connects to `PUBLIC_HOST:8891/9307` and starts
   using `PUBLIC_HOST:30000+` for live video.

5. Check the result:

```bash
curl -sk 'https://127.0.0.1/device_wifi_register_result_v2?rcode=<qrKey>' | jq
curl -sk 'https://127.0.0.1/app_group/list_v2/<session_id>/APK_...' | jq
```

## Camera REST compatibility

Implemented:

| Path | Purpose |
|---|---|
| `/device_check/<udid>` | registration/status check |
| `/device_wifi_register_v2/...` | QR binding + server map |
| `/device_set_wifi/...`, `/device_edit_network/...` | Wi-Fi config ack |
| `/device_update_battery_level_v2/...`, `..._v3/...` | battery update |
| `/device_update_version_v2/...` | firmware version update |
| `/get_oss_config_v3/<udid>` | OSS bucket/endpoint |
| `/oss_sync_file_v6?...` | recording metadata |
| `/file_notification?...` | PIR / push event |
| `/device_ota_latest/<udid>` | no OTA |
| `/check_chip/...`, `/device_replenish_v3/...` | success ack |

Unknown camera REST paths return `{"resultCode":0,"msg":"","content":[]}` so a
different firmware build can still make progress.

## OSS storage

Files are stored under:

```text
data/oss/<bucket>/<object-key>
```

The camera uploads:

- `PUT /YYYYMMDD/HHMM/<...>.jpg`
- `POST /<sn>/YYYYMMDD/<...>.ts2?append&position=N`

`oss_sync_file_v6` creates a `Recording` row. `file_notification` creates an
`Event` row (PIR, doorbell, etc.). The viewer's `oss_get_files_v11` reads
`Recording` rows, and signed GETs are served by the same OSS handler (the
signature is accepted but not verified).

A background worker (`app/videos.py`) converts uploaded `.ts2` clips to
H.264/AAC MP4 after the upload has been idle for ~20 s.  It keeps the
encrypted original under `data/oss/originals/<sn>/<date>/`, writes the MP4
into the gallery bucket, and updates the `Recording` row.  The gallery API
only exposes portable extensions, so new clips appear automatically.  The
worker also handles the camera's all-zero recording key as well as 16-char
`pk` values.  Tune it with `TS2_SCAN_INTERVAL`, `TS2_SETTLE_SECONDS` and
`TS2_RETRY_SECONDS`.

For the local Android viewer build, the backend also exposes a direct media
route that avoids virtual-host OSS names and supports HTTP Range requests:

```text
http://<PUBLIC_HOST>:8000/media/<bucket>/<object-key>
```

The viewer's `AiwitClient.signedDownloadUrl()` uses this route when
`AIWIT_LOCAL_BACKEND=true`.

## Command server

`app/cmd_server.py` listens with TLS on:

- `8891` — app/viewer (`cmd_servers[].tls_port`)
- `9307` — camera (`tcp_servers[]`)

It handles concatenated JSON objects. Supported commands include `app-login`,
`heartbeat`, `wakeup`, `preview-start`, `fast-streaming`, `ping`,
`devices-state`, `preview-finish`, `device-heartbeat`, `device-state`.

`wakeup` allocates a `pk` and a UDP video/speak port in `30000-30127` and sends
the notifications to both peers. The UDP relay is in `app/relay.py`.

## Limitations

- This is a compatibility backend, not a full clone of the vendor cloud.
- Live video is relayed as opaque UDP; the Android client still needs the
  vendor's AES/`pk` and RTP parsing (already in `aiwit-viewer`'s native code).
- OSS signatures are not validated and STS tokens are dummies. Do not expose
  the backend to the public internet.
- The camera must use the vendor hostnames; use `/etc/hosts`/local DNS.
- TLS is self-signed. The camera ignores it; browsers/Android clients need the
  CA or a trust-all build for local testing.

## Development

```bash
cd backend
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

export DATA_DIR=$PWD/data OSS_DIR=$PWD/data/oss \
       DB_URL=sqlite:///$PWD/data/aiwit.db \
       PUBLIC_HOST=127.0.0.1 CMD_PORT=18891 CAMERA_CMD_PORT=19307 \
       UDP_BASE=31000 TLS_CERT=$PWD/certs/cert.pem TLS_KEY=$PWD/certs/key.pem
uvicorn app.main:app --reload --port 8000
```

Tests can use plain HTTP; Caddy is only needed for the camera's `:80`/`:443`
vendor hostnames.
