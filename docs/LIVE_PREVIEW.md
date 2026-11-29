# Live preview — relay / KCP path

Status (2026-11-28): **working**. The EKEN BT60 Plus streams 1280x720 HEVC
through the local UDP relay/KCP path to the Android viewer at ~20 fps, with a
persistent MediaCodec decoder. Verified with 5356 decoded frames, 0 RTP
sequence gaps and a visible, updating camera image over several minutes.

This document describes how the live-preview path is implemented, which
protocol details matter, and how to debug it. For the older reverse-engineering
notes see `LIVE_PREVIEW_PATHS.md`, `PATH_B_KCP.md` and `P2P_FINDINGS.md`.

---

## 1. High-level flow

```text
camera `ciapp`
  HEVC encoder 1280x720, ~20 fps, ~1500 kbps
  rtp_send_relay_enable_set(1)          (after 131090 with peer + kcp=1)
  relay_video KCP sender                (nodelay=1, NACK-driven)
  VCTP2PFec wrapper                     (20-byte header)
        │
        │ UDP 192.168.1.239:30000
        ▼
backend relay (`backend/app/relay.py`)
  unwrap FEC → parse KCP → ACK/NACK → strict in-order buffer
  forward the inner RTP packet to every registered viewer socket
        │
        │ UDP :<ephemeral viewer port>
        ▼
Android app (`LiveSession.kt` + `HevcDecoder.kt`)
  0x90/XOR control + RTP parse + AES-128-CBC (n1.c.k / PkAes)
  HEVC depacketizer (AP / FU / raw NAL, AU by RTP timestamp)
  MediaCodec `video/hevc` persistent decoder
  Bitmap → `frameFlows` StateFlow → `CameraDetailScreen`
```

The camera also sends a second, separate FEC-wrapped RTP stream (payload type
97, small packets at ~30 packets/s). The viewer does not decode it and it is
not needed for the video path; live preview currently carries **video only**.

---

## 2. Endpoints and constants

| Item | Value |
|---|---|
| Camera | `192.168.1.160` (`EKDB_C712E448-8E36-D84A-7F8A-DD4BEE225549`) |
| Backend host | `192.168.1.239` |
| Camera TLS command channel | `8891` (`cloud.py` advertises `0x0222BB`) |
| Camera plain standby channel | `9307` (`0x01245B`, binary protocol) |
| UDP relay video / speak | `30000` / `30001` (first pair; `UDP_BASE=30000`, `UDP_COUNT=128`) |
| Camera→cloud OSS/API | all vendor hostnames point at `192.168.1.239` |
| AES | AES-128-CBC, key = IV = 8-char `pk` zero-padded to 16 bytes |
| `pk` example | `Y9e1NSvt` |
| Sync XOR key | ``jq_Q#`@Ui{&Nx:1HVMrvw$zKT[GX<9Wg`` |
| Sync signature | `"0" + md5("eead%Hb27Zf$v#vG" + appSn + "sync")` |
| HEVC | Main profile, 1280x720, yuvj420p (full range), ~1.5 Mbps, ~20 fps |

The camera stores the command port in **both** files:

```text
/etc/ciconfig.ini        cmd_server_port = 139963   (0x0222BB = TLS 8891)
/mnt/UDISK/ciconfig.ini  cmd_server_port = 139963
```

`/mnt/UDISK/ciconfig.ini` is a backup the firmware can prefer. If it contains
`74843` (plain 9307) the camera connects to the wrong channel even when `/etc`
is correct.

---

## 3. Backend implementation

### 3.1 Command channel and preview lifecycle (`backend/app/cmd_server.py`)

1. The app sends `wakeup` for a camera SN over TLS 8891.
2. The backend builds a relay session:

   ```text
   relay.allocate(peer)  -> (video_port, speak_port) = (30000, 30001)
   pk = last saved 8-char pk, or a new random one
   ```

   `pk` is persisted in `backend/data/last_pk.json` and reused so the camera
   and viewer agree even if one reconnects first.

3. The camera is woken with a UDP `{"what":132000,...}` datagram if it has a
   recent keepalive address, otherwise the preview is queued
   (`pending_preview[peer]`) until the camera logs in on 8891.
4. When the camera is connected the backend sends `131090` and `131093`:

   ```json
   {"what":131090,"uid":"EKDB_...","peer":"APK_...","pk":"Y9e1NSvt",
    "ip":"192.168.1.239","video_ip":"192.168.1.239","relay_ip":"192.168.1.239",
    "video_port":30000,"audio_port":30000,"speak_port":30001,
    "port":30000,"relay_port":30000,"relay_speak_port":30001,
    "kcp":1,"p2p":1,"state":2,"mode":3,...}
   ```

   A **non-empty `peer`** is required: `ciapp` branches at `0x5b180`, calls
   `rtp_send_relay_enable_set(1)` and switches to the KCP `relay_video` sender.
   `kcp=1` selects KCP; without it the camera keeps the plain relay path.

5. `_preview_loop` runs while the app session exists and every 2 s:

   - sends a synthetic viewer `cmd:sync` (`from=1`) to the camera,
   - sends `{"clients_cnt":1,"relay_enable":1,"video_recv_rate":0.0}`,
   - every 8 s re-sends the `131090` payload.

   The sync tells the camera a viewer is present; the relay-control JSON is
   consumed by `check_app_client_count` and keeps KCP enabled.

### 3.2 UDP relay (`backend/app/relay.py`)

`RelayProtocol` is one asyncio datagram endpoint per relay port. It classifies
camera traffic by source IP **or** by the shape of KCP/FEC headers (rootless
podman can rewrite the source address).

**Camera sync** (0x90 + XOR JSON):

```json
{"cmd":"sync","udid":"EKDB_...","peer":"APP","type":"udp","k":"...","from":3}
```

- `camera_sync_addr` is remembered.
- A new address starts a fresh RTP cache (`rtp_cache.clear()`).
- The relay replies with the relay-control JSON.
- The camera punch packet is also forwarded to its RTP socket.

**Viewer sync** (`from=1`):

- The viewer address is added to `peers`, so forwarded RTP goes there.
- A short replay of the last 96 cached packets is sent **only within the first
  5 s of the camera session**. It exists so a viewer that joins right after the
  camera's first IDR still gets the parameter sets; it is disabled afterwards
  to avoid mixing old packets with live ones.

**FEC** — `_handle_fec`:

```text
offset  size  meaning
0       4     magic ff 73 15 ff
4       4     group id (high 16 bits = group)
8       2     flags
10      1     i (packet index in group)
11      1     n (group size)
12      1     k (number of data packets)
13      1     app type
16      4     timestamp
20      ...   payload: a KCP segment or an RTP packet
```

`i >= k` are Reed-Solomon parity packets and are dropped (the relay does not
need to recover on a healthy LAN). `i < k` payloads are parsed as KCP if they
look like KCP, otherwise forwarded as plain RTP.

**KCP** — header `struct "<IBBHIIII"`:

| field | meaning |
|---|---|
| `conv` | connection id |
| `cmd` | 81 PUSH, 82 ACK, 83 WASK, 84 WINS, 85 NACK |
| `frg` | fragment number |
| `wnd` | window |
| `ts` | timestamp |
| `sn` | sequence number |
| `una` | receiver's next expected SN |
| `len` | payload length |

On PUSH the relay:

1. Buffers the payload in `KcpState.pending[sn]`.
2. Sends `ACK(sn, una=next_sn)`.
3. Calls `_drain_kcp`, which releases payloads **strictly in SN order**.

The camera runs KCP with `nodelay=1`. In that mode the vendor `ikcp_input`
**ignores ACKs** and retransmits from its own timer, while `IKCP_CMD_NACK`
(85) moves the requested segment back into the send buffer. The relay
therefore sends a NACK every 100 ms while a hole exists:

```python
# relay.py :: _drain_kcp / _send_nack
if now - state.last_nack >= 0.10:
    self._send_nack(addr, state.conv, state.next_sn, max(state.pending))
# header: cmd=85, sn = max_received - una, una = missing_sn
```

If the hole is still missing after `KCP_GAP_TIMEOUT = 2.0` s, the relay skips
it (`KCP gap skip`) so playback resumes. That path is rare on the LAN and is
logged as a warning.

Diagnostics:

```text
KCP from camera ... conv=... first sn=0 len=...
KCP stats ... pkts=1500 fwd=1173 rtx=268 nack=36 skips=0 pending=0
RX sources total=... {("192.168.1.160", 47571): 1672, ("192.168.1.160", 58948): 1328}
```

`fwd` should track the video packet rate, `nack` should be small, and `skips`
should stay 0. A growing `pending` plus a frozen `fwd` means the camera stopped
producing frames (standby) or the NACK/ACK path is not reaching it.

### 3.3 Camera keepalive / sleep (`backend/app/cloud.py`)

The CHECK_SERVER response includes `sleep_interval`. It used to be `15`, which
made the camera enter standby ~15 s after boot. It is now `86400` for the
mains-powered bench camera. The response also advertises the TLS port as
`0x0222BB` (8891).

---

## 4. Camera side (`ciapp`)

- Encoder: `fua_video_set_encoder_level ch[0] ... bitrate 2000 -> 1500`,
  `1280x720`, 20 fps, HEVC Main.
- `131090` with non-empty `peer` and `kcp=1` turns on `relay_video`.
- KCP context `relay_video` window is 128 in the firmware log
  (`[KCP (relay_video): 0 0 0 128 0 ...]`), nodelay sender.
- Video is sent as KCP segments (`cmd=81`), wrapped in `VCTP2PFec` groups.
- A second FEC-wrapped RTP stream (payload type 97) is also sent; it is not
  decoded by the viewer and is not needed for video.
- Standby path (cold boot, `wakeup_type >= 4`):

  ```text
  [~2.8 s] factory not connect...
  [~2.8 s] common_i_stream_stop is stop, fua_video_stop
  [~2.8 s] set_other_data_flag(1), set_wow_info  → MCU cuts SoC power
  ```

  These locations matter:

  | Virtual address | Meaning | Bench value |
  |---|---|---|
  | `0x177b4` | `FUN_00016a7c` factory-timeout `bhi` branch | ARM NOP `e1a00000` |
  | `0x15c778` | `nn_thread_main` wait timeout (`DAT_0015c778`) | `0x7fffffff` |
  | `0x170b4` | `main` live-branch guard (`bne 0x17798`) | ARM NOP (force live loop) |
  | `0x5db68` | `cmd_server_start` retry limit | `cmp r8,#0x14` |
  | `0x1736b8/0x1736bc` | standby flag / 15 s base | `0` |
  | `0x294d0` | `set_other_data_flag` (MCU command `0x1f=1`) | `bx lr` |
  | `0x29214` | `set_wow_info` | `bx lr` |
  | `0x5c9cc` | `cmd_server_set_standby` | `bx lr` |

The working stay-awake mechanism is `/etc/ciapp_early_patch.sh` (jffs2). It is
called at the very top of `/etc/init.d/rcS` and starts a background watcher
that waits for the `ciapp` pid and patches `/proc/<pid>/mem` within ~1.5 s —
before the 2.8 s factory check. The bind-mount wrapper over
`/usr/bin/ciapp` is **not** reliable: `/usr/bin` is squashfs read-only,
`pseudo_init` execs ciapp at ~0.5 s, and `/mnt/UDISK` is only mounted later by
rcS. See `LIVE_PREVIEW_PATHS.md` for the full log and the wrapper race.

The minimal set for the local backend is: `0x177b4`, `0x15c778`, `0x5db68`
(cmd-server retry), `0x170b4` (force the live loop) and the backend sequence
`131090 → 131091 → 131093 → 131090`. The `0x1736b8/bc`, `0x294d0`,
`0x29214`, `0x5c9cc` no-ops are the optional sleep/MCU patches; remove them
to keep the camera's designed standby. The mic/AAC patches are only for
camera audio. See `AUDIO_BRINGUP.md` for the full minimal-set tables.

### Restoring battery/sleep behavior (later)

The bench patches are runtime writes; the read-only squashfs is untouched, so
none of this is permanent unless `/etc` is reflashed.

To go back to the stock battery behavior:

1. Keep `0x177b4` and `0x15c778` if the camera must survive a cold boot long
   enough to reach Wi-Fi. Without them the stock app exits at ~2.8 s when the
   cloud is not reachable yet (and then the MCU cuts SoC power).
2. Remove the `0x5c9cc`, `0x29214`, `0x294d0` writes and the
   `0x1736b8/0x1736bc` clears from `/etc/ciapp_early_patch.sh`. That restores
   `cmd_server_set_standby`, `set_wow_info` and `set_other_data_flag(1)`.
3. Set `sleep_interval` in `backend/app/cloud.py` back to the desired idle
   timeout (stock was `15` seconds) and rebuild the backend.
4. Reboot/power-cycle the camera. The memory patches are gone, so the normal
   standby and MCU sleep/wake path apply again.
5. `/etc/ciapp_wrap` is unused (the bind-mount lost the rcS race); it can be
   deleted without affecting the camera.

A sensible middle ground for a battery device is to keep the factory/NN
patches so the camera can boot to Wi-Fi, restore the standby/MCU-cut patches
and a short `sleep_interval`, and let the existing preview keepalive keep it
awake only while a viewer is connected.

---

## 5. Android app implementation

### 5.1 Preview start (`LiveSession.onPreviewStartReply`)

- Receives `pk`, `cloudIp` (relay IP), `video_port`, `speak_port` from the
  command channel.
- Stores the `pk` per device, plus a history/fallback list (the camera can
  keep using the previous session's key for a few frames).
- Starts (or reuses) `runUdpVideoSupervisor`, which owns the receiver and
  restarts it after a crash or a 4 s receive watchdog.
- `resetStreamState()` clears per-session state: AU/FU buffers, parameter
  sets, `seenSeqs`, `lastVideoSeq`, `needKeyframe`, `decodedOnce`.

### 5.2 UDP receiver (`runUdpVideoReceiver`)

- Opens a plain `DatagramSocket()` (ephemeral local port).
- Sends `cmd:sync` (`from=1`) every 500 ms from that socket, so the relay sees
  the viewer address and forwards RTP to it.
- A second socket sends `cmd:sync` (`from=2`) and
  `cmd:rdsession-heartbeat` to `speak_port` every second. The heartbeat carries
  packet counters; without it the cloud/firmware can stop the stream.
- 250 ms receive timeout; a 4 s watchdog closes the socket and the supervisor
  recreates it.
- Every incoming datagram goes through `xorDecodeIfNeeded()` and then
  `n1.c.k()`.

### 5.3 0x90 wrapper and XOR

Control/relay packets start with `0x90` followed by 11 zero bytes; the body is
XOR-ed with `SYNC_XOR_KEY`:

```kotlin
private fun xorDecodeIfNeeded(data: ByteArray): ByteArray? {
    if (data[0] != 0x90.toByte()) return data
    val out = ByteArray(data.size - 12)
    for (i in out.indices)
        out[i] = (data[i + 12].toInt() xor XOR_KEY[i % XOR_KEY.size].toInt()).toByte()
    return out
}
```

`buildSyncPacket()` and `buildRdSessionHeartbeatPacket()` do the inverse and
prepend the 12-byte header.

### 5.4 RTP parse and AES (`n1.c.k` + `PkAes.java`)

- A plain RTP packet starts with version bits `0x80..0x83`.
- The 12-byte header holds: type (`h&0x7f`), sequence (bytes 2-3 big-endian),
  timestamp (bytes 4-7) and a 4-byte **plaintext length** in bytes 8-11
  (little-endian). That field is not an SSRC in this firmware.
- The payload is decrypted with AES-128-CBC, key = IV = the 16-byte pk buffer
  (8 ASCII chars + 8 zero bytes), then truncated to that length.

`PkAes.decrypt()` exists because the vendor JNI reads the key from a Java
string pointer and behaves unpredictably for 8-character pks.

### 5.5 HEVC depacketization and AU assembly

`decodeDirect()` receives an `n1.c` frame and dispatches on the RTP payload
type:

- **96 / 100** → `handleHevcPayload()`.

`handleHevcPayload()` looks at the first HEVC NAL header byte:

| kind (`byte0 >> 1`) | meaning | handling |
|---|---|---|
| 32 / 33 / 34 | VPS / SPS / PPS | stored in `hevcParams` as Annex-B |
| 48 | aggregation packet (AP) | 2-byte header, then 2-byte length-prefixed NALs |
| 49 | fragmentation unit (FU) | 3-byte header, S/E bits, reassemble in `fuBuffer` |
| other | raw NAL | used as-is |

Every complete NAL is appended to `auBuffer` together with a 4-byte Annex-B
start code. AUs are keyed by the RTP timestamp (`auTs`): when a NAL with a new
timestamp arrives, `flushAccessUnit()` decodes the previous AU.

`hevcFormat()` supplies VPS+SPS+PPS, and the decoder receives:

```text
VPS SPS PPS + (start code + NAL)*   (Annex-B)
```

### 5.6 Gap and keyframe handling

Before parsing an RTP payload, `decodeDirect()` compares the sequence number
with `lastVideoSeq`:

```kotlin
if (prev != null && seq != ((prev + 1) and 0xffff)) {
    dropPendingAccessUnit(deviceSn)
    needKeyframe.add(deviceSn)
}
```

A hole means the pending AU is incomplete and its reference chain is broken.
The AU is dropped, and every following non-key AU is dropped until a complete
IDR arrives (`needKeyframe` is cleared only after a successful keyframe
decode). The relay tries to prevent this by NACK + in-order delivery, but the
gate is the safety net.

### 5.7 Persistent MediaCodec decoder (`HevcDecoder.kt`)

**Why not `EZMediaUtils.decodeH265FrameWithData`:** the JNI function
(`libEZMediaUtils.so` `Java_..._decodeH265FrameWithData` → `0x65a0` →
`decodeH265FrameToRGB` at `0x55bc`) allocates a new `AVCodecContext` and calls
`avcodec_open2` for **every frame**, decodes one packet and frees the context.
P-frames have no reference picture, so FFmpeg returns gray concealment. The
same AU decoded with the host `ffmpeg -f hevc` produces the correct image, so
the bitstream was never the problem.

`HevcDecoder` instead keeps one `MediaCodec` `video/hevc` instance per device
for the whole session:

```kotlin
val c = MediaCodec.createDecoderByType(MediaFormat.MIMETYPE_VIDEO_HEVC)
c.configure(MediaFormat.createVideoFormat(..., 1280, 720), null, null, 0)
c.start()
// per AU: dequeueInputBuffer -> queueInputBuffer(annexB) -> dequeueOutputBuffer
// getOutputImage -> YUV_420_888 -> ARGB IntArray -> Bitmap
```

The output image is converted with BT.709 limited-range fixed-point
coefficients. The decoder is created on the first AU, survives receiver
restarts (the next IDR resets its reference state), and is released in
`LiveSession.stop()`.

### 5.8 UI

`flushAccessUnit()` publishes the Bitmap to
`frameFlows[deviceSn] = MutableStateFlow<Bitmap?>`. `CameraDetailScreen`
collects that flow and renders the bitmap; it shows “Waking up…” only while
the flow is `null`. The camera is mounted sideways on the bench, so the image
is rotated 90° — rotation is intentionally not applied.

---

## 6. Wire formats (quick reference)

### 6.1 0x90 control packet

```text
byte 0     0x90
bytes 1-11 zero
bytes 12…  XOR(JSON, "jq_Q#`@Ui{&Nx:1HVMrvw$zKT[GX<9Wg")
```

### 6.2 RTP video packet

```text
0      version/flags (0x80..0x83)
1      marker + payload type (96/100 for video)
2-3    sequence (big endian)
4-7    timestamp (camera clock, 1 kHz)
8-11   plaintext length (little endian in this firmware)
12…    AES-128-CBC(ciphertext, key=IV=pk)
```

### 6.3 KCP header

`<IBBHIIII` = `conv, cmd, frg, wnd, ts, sn, una, len`; commands 81/82/83/84/85.

### 6.4 VCTP2PFec header

20 bytes: magic `ff 73 15 ff`, group id, flags, `i`, `n`, `k`, app type,
timestamp, then a KCP segment or RTP packet.

---

## 7. Troubleshooting

| Symptom | Check | Fix |
|---|---|---|
| Gray/garbage frames, “hint of an image” | `adb logcat -s HevcDecoder` says `MediaCodec HEVC decoder started`; dump `key.au` and decode with host `ffmpeg -f hevc` | Use `HevcDecoder` (MediaCodec), not `EZMediaUtils` |
| App stuck “Waking up…” | backend log `camera command channel logged in`; `ss -tn \| grep 8891` | camera must be on TLS 8891; fix both ciconfig files |
| Camera dies ~3 s after boot | UART: `factory not connect...` | NOP `0x177b4` in the rcS watcher |
| Camera dies ~15 s / standby | CHECK_SERVER `sleep_interval`; `fua_video_stop` | `cloud.py sleep_interval=86400`; watcher clears standby |
| `KCP stats` `fwd` frozen, `rtx` growing | camera stopped encoding or NACK not reaching it | check standby; check `_send_nack` and source port |
| `video seq gap` in app | relay `KCP gap skip` / `pending` | relay in-order buffer + NACK; app drops damaged AUs |
| No UDP at all | `no UDP for 4s — restarting receiver` | relay peers empty / camera not sending; check viewer sync |
| PIR stops uploading | `file_notification?event=PIR`, OSS files | `other_data.dat` reset (see `../AGENTS.md`) |

Useful logs:

```bash
# backend
podman logs -f backend_backend_1 | grep -E 'camera command|relay sync|KCP|FEC|gap skip'
# app
adb logcat -s LiveSession HevcDecoder CloudMsg
# camera status (opening the UART resets the SoC)
python3 aiwit_mitm/camera_serial.py status
```

---

## 8. Verification

The current build was verified on the bench camera with the emulator viewer:

```text
backend: camera command channel logged in: EKDB_C712E448-...
backend: camera relay sync ... enabling relay/KCP
backend: KCP stats pkts=1500 fwd=1173 rtx=268 nack=36 skips=0 pending=0
app:     MediaCodec HEVC decoder started 1280x720
app:     HEVC output format 1280x720
app:     direct decode ok 1280x720 ts=... key=true au=23027
app:     direct decode ok 1280x720 ts=... key=false au=...
         5356 decodes, 0 `video seq gap`, 2 startup nulls
screen:  consecutive screenshots differ; blue wall/desk/shelf visible
PIR:     20261128084841.jpg + .ts2 (3.87 MB) -> 20261128084841.mp4 (11.1 MB)
```

Reproduce the bitstream check:

```bash
adb pull /sdcard/Android/data/com.the412banner.aiwitviewer/files/key.au /tmp/key.au
ffprobe -f hevc /tmp/key.au
ffmpeg -f hevc -i /tmp/key.au -frames:v 1 -update 1 /tmp/key.png
```

If `key.png` shows the scene but the app is gray, the app is using the old
per-frame vendor decoder; if `key.png` is gray, the camera/encoder is producing
gray and the problem is upstream.

---

## 9. File map

| Path | Role |
|---|---|
| `backend/app/cmd_server.py` | TLS 8891, 131090/131093, preview loop, UDP wake, plain 9307 |
| `backend/app/relay.py` | UDP relay, FEC unwrap, KCP ACK/NACK, in-order delivery, replay |
| `backend/app/cloud.py` | CHECK_SERVER config, TLS port encoding, `sleep_interval` |
| `aiwit-viewer/.../data/LiveSession.kt` | UDP receiver, 0x90/XOR, RTP/AES, HEVC depacketizer, AU/IDR gating |
| `aiwit-viewer/.../data/HevcDecoder.kt` | persistent MediaCodec HEVC decoder, YUV→ARGB |
| `aiwit-viewer/.../java/n1/c.java` | RTP header parse, `PkAes` call |
| `aiwit-viewer/.../java/n1/PkAes.java` | exact camera AES-128-CBC |
| `aiwit-viewer/.../ui/CameraDetailScreen.kt` | renders `frameFlows` bitmap |
| `/etc/ciapp_early_patch.sh` (camera) | rcS watcher: factory/NN/standby patches |
| `aiwit_mitm/camera_stay_awake.sh` | reference implementation of the runtime patches |

---

## Two-way audio

The live intercom is implemented and verified in both directions.  See
`TWO_WAY_AUDIO.md` for the AAC playback path, the AMR-WB talkback packet
format, the relay's speaker-socket learning, and the camera audio-output
gates.
