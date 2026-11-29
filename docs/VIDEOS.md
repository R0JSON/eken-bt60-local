# Video gallery and clip conversion

## Current gallery

The backend now converts camera `.ts2` clips to portable H.264/AAC MP4
automatically.  The gallery contains:

```text
2026-11-15 22:50:29  62.0 s  17,868,786 bytes  20261115225029.mp4
2026-11-18 14:14:37  56.4 s   4,978,456 bytes  20261118141437.mp4
2026-11-18 14:15:37  55.9 s  10,656,293 bytes  20261118141537.mp4
2026-11-18 14:17:20  57.3 s   7,235,832 bytes  20261118141720.mp4
2026-11-18 14:25:05  51.1 s   3,002,993 bytes  20261118142505.mp4
```

All are standard H.264/AAC MP4, 1920x1080, 20 fps, with AAC 16 kHz mono
audio.  They open directly in VLC, a browser, or any external player.

Example URL:

```text
https://192.168.1.239/media/de1-aiwit/EKDB_C712E448-8E36-D84A-7F8A-DD4BEE225549/20261118/20261118141720.mp4
```

Range requests work, so players can seek.

The original camera files are preserved outside the gallery bucket:

```text
backend/data/oss/originals/EKDB_C712E448-8E36-D84A-7F8A-DD4BEE225549/
  20261115/20261115225029.ts2
  20261115/20261115225029_hevc.mp4
  20261118/20261118141437.ts2
  20261118/20261118141537.ts2
  20261118/20261118141720.ts2
  20261118/20261118142505.ts2
```

Older, broken/unportable clips were moved to:

```text
backend/data/oss/quarantine/ts2_reset/
```

## Automatic conversion

`backend/app/videos.py` runs a background task from the FastAPI lifespan.
Every 10 seconds it scans the gallery bucket for `.ts2` files whose upload
has been idle for at least 20 seconds.  For each one it:

1. builds a list of candidate AES keys,
2. parses and validates the `.ts2` records,
3. transcodes video to H.264 and audio to AAC in MP4,
4. writes the `.mp4` next to the original object,
5. moves the original `.ts2` to `oss/originals/<sn>/<date>/`,
6. updates the `Recording` row to point at the `.mp4` and stores the real
   duration.

The gallery API only returns the converted file, so newly uploaded clips
appear without any manual step.  The worker is single-threaded; it processes
clips one at a time so a 1080p transcode does not starve the API.

Tuning (environment variables):

```text
TS2_SCAN_INTERVAL=10   seconds between bucket scans
TS2_SETTLE_SECONDS=20  upload idle time before conversion
TS2_RETRY_SECONDS=300  retry delay after a failed/missing key
```

### Key handling

The `.ts2` payload is AES-128-CBC with `key = IV = <16-byte recording key>`.
The camera's key depends on its current state:

- the preserved 2026-11-15 clip uses the 16-character key
  `QfGXMXQdGn5dveWS`;
- the 2026-11-18 camera session records with an all-zero 16-byte key (the
  key buffer is zero after boot and PIR recording starts before any session
  key is applied).

The converter tries the zero key first, then keys from the `Recording` row
and from `data/recording_pk.json`, `data/last_pk.json`, and an optional
`data/ts2_keys.json`.  Both 16-character keys and 8-character session pks
are expanded into possible 16-byte keys.  A clip is accepted only if the
decrypted video starts with a valid Annex-B/VPS/SPS/PPS sequence.

## API behaviour

`GET /oss_get_files_v11/<session>/<YYYYMMDD>/<sn>/0/0/0`:

- returns only recordings whose `time` starts with the requested day,
- returns only playable video extensions:
  `.mp4`, `.m4v`, `.ts`, `.mkv`,
- never falls back to “all recordings” when the requested day is empty.

Current results:

```text
20261115 -> 1 item  (the preserved 62 s clip)
20261117 -> 0 items
20261118 -> 4 items (all automatic conversions)
```

## Manual conversion tool

The host-side helper and the backend share `backend/app/ts2.py`:

```text
python3 backend/scripts/convert_ts2.py INPUT.ts2 PK OUTPUT.mp4
python3 backend/scripts/convert_ts2.py INPUT.ts2 OUTPUT.mp4
```

The second form tries the zero key and any keys passed with `--pk` /
`--key-hex`:

```text
python3 backend/scripts/convert_ts2.py INPUT.ts2 OUTPUT.mp4 \
  --pk QfGXMXQdGn5dveWS
python3 backend/scripts/convert_ts2.py INPUT.ts2 OUTPUT.mp4 \
  --key-hex 00000000000000000000000000000000
```

Requirements on the host:

```text
ffmpeg
python3 -m pip install cryptography
```

The backend image already includes both; `backend/Dockerfile` installs
`ffmpeg` and `backend/requirements.txt` pins `cryptography`.

## `.ts2` format

The `.ts2` file is not MPEG-TS.  It is a sequence of records:

```text
u32 magic 0x1c021dd1 (bytes d1 1d xx 1c; xx=1 video, 2 audio, 5 keyframe)
u32 pts (milliseconds)
u32 payload length
16 bytes stream metadata
payload, AES-128-CBC with key = IV = recording key, zero-padded to 16
```

Video payloads are H.264/H.265 Annex-B NALs; audio payloads are AAC ADTS.
A few older clips have malformed AAC; the converter retries video-only when
the audio stream cannot be decoded.
