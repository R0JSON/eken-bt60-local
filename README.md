# EKEN BT60 Plus — local AIWIT stack

Local replacement for the AIWIT/GDXP cloud used by the bench **EKEN BT60 Plus**
door viewer (`EKDB_C712E448-...`): a FastAPI backend (REST, OSS, TLS command
channel, UDP relay), a modified Android viewer, and camera-side analysis
tooling.

## Layout

| Path | Contents |
|---|---|
| `backend/` | FastAPI backend, OSS storage, relay/KCP/FEC, `.ts2` → MP4 worker |
| `aiwit-viewer/` | active Android client |
| `mobile_app/aiwit-viewer/` | second app copy |
| `aiwit_mitm/` | UART/MITM/P2P analysis scripts and camera-side tools |
| `docs/` | engineering notes (protocol, live preview, audio, handoff) |
| `extractions/`, `dump*.bin` | firmware analysis artifacts (local only) |

## Quick start

```bash
# backend
cd backend
podman-compose up -d --build
curl -s http://127.0.0.1:8000/health | jq
```

```bash
# Android app (JDK 17 required)
cd aiwit-viewer
./gradlew -Dorg.gradle.java.home=$HOME/.jdks/openjdk-17.0.2 --no-daemon :app:assembleDebug
```

```bash
# camera UART console
python3 aiwit_mitm/camera_serial.py status
```

## Documentation

- [`docs/LIVE_PREVIEW.md`](docs/LIVE_PREVIEW.md) — live video/relay architecture
- [`docs/TWO_WAY_AUDIO.md`](docs/TWO_WAY_AUDIO.md) — intercom/talkback protocol
- [`docs/AUDIO_BRINGUP.md`](docs/AUDIO_BRINGUP.md) — microphone bring-up and camera patches
- [`docs/VIDEOS.md`](docs/VIDEOS.md) — recordings/`.ts2` pipeline
- [`docs/FIRMWARE_UPDATE.md`](docs/FIRMWARE_UPDATE.md) — OTA protocol (camera, cloud, app)
- [`AGENTS.md`](AGENTS.md) — detailed operations, addresses and test procedures

## Safety

Lab-only setup: self-signed TLS and unchecked OSS signatures are intentional.
Do **not** expose ports 80/443/8891/9307/30000+ to the internet.
