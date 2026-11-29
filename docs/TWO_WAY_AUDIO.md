# Two-way audio (live intercom)

> **Status update (2026-11-29):** see [`AUDIO_BRINGUP.md`](AUDIO_BRINGUP.md),
> especially its **“Minimal camera-side set”** section. The AAC
> transport/decoder and AMR-WB talkback work; the ring is allocated via the
> `0x170B4` live-loop NOP and the vendor 131090 → 131091 → 131093 → 131090
> sequence. The **microphone content is not verified**: raw ADC on MIC1/MIC2
> (both modes, max gain) shows only ~316 codec noise with a voice/clap, and
> the physical capsule is suspect.

Status (2026-11-28): **working both ways** on the bench BT60 Plus.

- Camera → app: AAC-LC 16 kHz mono, RTP PT 97, decoded with MediaCodec and played
  through AudioTrack. Verified by non-zero PCM + an active AudioTrack.
- App → camera: microphone → **AMR-WB** (MediaCodec), RTP PT 98, forwarded by the
  relay to the camera's speaker socket and played by the camera. Verified with a
  1 kHz test tone: the room recording shows a **11.3×** 1 kHz peak during the
  tone versus the noise floor before/after (1.16 / 0.91).

The camera has no G.711 decoder in this firmware. Talkback **must be AMR-WB**.

## 1. Data flow

```text
camera mic
  faac_encode (AAC-LC, 16 kHz, mono, ADTS, 1024 samples = 64 ms)
  rtp_stream_send_audio (PT 97) + AES-128-CBC(pk)
        │  UDP 30000
        ▼
backend relay  ──► viewer socket (same 30000 protocol)
        │
        ▼
app LiveSession: type 97 → AacAudioPlayer
  MediaCodec audio/mp4a-latm (csd from ADTS) → AudioTrack 16 kHz mono

app microphone (16 kHz PCM16)
  AmrWbEncoder (MediaCodec audio/amr-wb, 23.85 kbit/s)
  RTP PT 98 (0xE2), payload [TOC][speech], 61 bytes (FT8), PLAINTEXT
        │  UDP 30001 (speak port)
        ▼
backend relay `_handle_speak`: forward verbatim to the camera's speaker socket
        │  UDP camera:<ephemeral, e.g. 33694>
        ▼
camera `thread_rtp_recv_main` (0x5288c):
  buf[0]==0x80, PT 98/88, 12-byte header
  amr_decode (0x45428, table DAT_001024d8) → 640 B PCM
  rtp_audio_recv_frame_push → eo_ringbuf
  audio_play_task → AWAudioOut_Play → speaker
```

## 2. Camera → app (AAC)

- The camera's live audio is **AAC-LC, 16 kHz, mono, ADTS**, one ADTS frame per
  RTP packet, payload type **97**. The first bytes are `ff f1 60 40 ...`; the
  ADTS frame length equals the RTP payload length (e.g. 217).
- AES is the same as video: AES-128-CBC, key = IV = the 8-char `pk` zero-padded
  to 16 bytes; the plaintext length is in RTP header bytes 8..11 (little-endian).
- `LiveSession` routes RTP type 97 (and 95/105) to `AacAudioPlayer` before the
  video path, using a separate `seenAudioSeqs` set because audio and video RTP
  sequence spaces are independent.
- `AacAudioPlayer` parses ADTS, builds the 2-byte AudioSpecificConfig (AAC-LC,
  16 kHz, mono = `0x14 0x08`), feeds raw AAC frames to MediaCodec, converts the
  decoder output to PCM and writes it to an AudioTrack at 16 kHz mono.

## 3. App → camera (AMR-WB talkback)

### 3.1 Encoder and RTP

`AmrWbEncoder` uses Android's `c2.android.amrwb.encoder`:

- 16 kHz, mono, 23.85 kbit/s (`KEY_BIT_RATE=23850`).
- Input: 640 bytes PCM16 = 320 samples = 20 ms.
- Output: one RFC 4867 **octet-aligned** frame, e.g. `44 f7 06 7b ...`, 61 bytes.
  `0x44` is the TOC: F=0, FT=8 (23.85 kbit/s), Q=1. The camera's WB table entry
  for FT 8 is **61 bytes**, so this is accepted.
- Do **not** add a CMR byte or a length prefix. The camera reads `payload[0]` as
  the TOC (`(payload[0] & 0x7f) >> 3` = FT) and compares `payloadLen` with
  `DAT_001024d8[FT]`.

`TalkbackSender` builds:

```text
80 E2 <seq16 BE> <ts32> <ssrc32> [TOC][speech]
```

- PT 98 (marker bit set; the camera masks it with `& 0x7f`).
- No AES on the speaker path; the payload is plaintext.
- One frame per 20 ms (50 pps); the mic path sends ~50 pps.

### 3.2 Relay speaker-socket learning

The camera's speaker receiver (`thread_rtp_recv_main` 0x5288c) owns an
**unbound UDP socket**. Its first `sendto` is the 0x90 `cmd:sync` with `from=3`;
after it is armed it sends `cmd:"listener-heartbeat"` every 5 s. That source
address is the **only** place talkback RTP can be delivered; the video KCP
socket (47571) is a different socket.

`backend/app/relay.py` `_handle_speak`:

1. On a 0x90 packet from the camera (source IP, `from=3`, or
   `cmd:"listener-heartbeat"`), records `self.camera_sync_addr = addr`.
2. For viewer talkback (AMR-WB RTP) and viewer sync/heartbeat, forwards the
   datagram **verbatim** to that address.
3. Drops camera-originated non-sync datagrams on the speak port.

The app's `from=2` sync/heartbeat is also forwarded there; it arms the camera
(`ctx+0x68 = 1`) and silences the 100 ms sync cadence.

### 3.3 Camera audio-output gates

The AMR ring buffer can be completely healthy while the speaker is silent. The
camera's standby/power transition calls `fua_audio_stop` and clears:

| global | meaning | required |
|---|---|---|
| `0x00163280` | `g_audio_output_inited` | 1 |
| `0x001632F0` | play gate (`audio_play_task`) | 1 |
| `0x0016354C` | audio subsystem running | 1 |
| `0x001632EC` | audio reinit request | 0 |

The rcS watcher in `/etc/ciapp_early_patch.sh` sets these every second and
NOPs the standby audio stops (`0x287c0`, `0x1ca9c`) best-effort. This is what
turned the working ring buffer into audible sound.

The receive-side counters are useful:

```text
speaker ctx = *(u32*)0x16981C
ctx+0x24 ringbuf, ctx+0x28 mode (1 = AMR-WB), ctx+0x4C pcm/frame (640)
ctx+0x50 RTP packet counter, ctx+0x54 lost/out-of-order
ctx+0x68 1 once a cmd:sync reply was seen
ringbuf write/read advance with decoded/played PCM; a <512-byte tail can stay
buffered (the player pops 512 B at a time), so a non-zero remainder is normal.
```

## 4. App UI and permissions

- `AndroidManifest.xml` declares `RECORD_AUDIO`; `MainActivity` requests it.
- `CameraDetailScreen.PushToTalk` calls `onTalkbackChanged`; `MainActivity`
  passes it to `LiveSession.setTalkback(deviceSn, active)`.
- `TalkbackSender` uses `AudioRecord` (`VOICE_COMMUNICATION`, fallback `MIC`),
  16 kHz mono PCM16, 640-byte reads.
- For reproducible tests without a microphone, `startTestTone()` (broadcast
  `com.the412banner.aiwitviewer.TEST_TONE` with `sn` and `on`) generates a
  1 kHz tone and uses the same encoder/sender.

## 5. Verification evidence

```text
Camera → app AAC:
  AacAudioPlayer: AAC csd profile=1 freqIdx=8 rate=16000 ch=1
  AacAudioPlayer: AudioTrack started 16000Hz mono buffer=4096
  AacAudioPlayer: AAC output 16000Hz ch=1
  AacAudioPlayer: first non-zero PCM sample after 1 frames
  audio_flinger: Track-1 active uid com.the412banner.aiwitviewer

App → camera AMR-WB:
  TalkbackSender: tone pcm min=-12000 max=12000 rms=8485
  AmrWbEncoder: first AMR-WB frame len=61 hex=44 f7 06 7b 38 d7 df 82
  relay: speaker socket from camera ('192.168.1.160', 33694) (listener-heartbeat)
  relay: audio RTP ('192.168.1.239', 52164) -> ('192.168.1.160', 33694)
         len=73 seq=0 pt=98 pkts=1
  room mic (USB): 1 kHz/median 1.16 before, 11.31 during, 0.91 after
  mic PTT: 302 packets / 6 s, relay forwarded pt=98
```

## 6. Troubleshooting

| Symptom | Check | Fix |
|---|---|---|
| `speaker target unknown; dropping talkback` | the camera's 0x90 `from=3` / `listener-heartbeat` must reach the speak port | keep the relay session active; check port 30001; camera login |
| Camera log `amr_decoder block_size_wb error 61 N` | payload length/TOC wrong; CMR byte or stripped TOC | send `[TOC][speech]`, no CMR, 61 bytes for `0x44` |
| Ring write advances, no sound | `*(u32*)0x163280` / `0x1632F0` | keep the watcher audio flags at 1; prevent `fua_audio_stop` |
| Talkback only works briefly | camera enters standby/power transition | wrapper/tmpfs + watcher patches; keep rcS hook |
| Camera→app audio silent | `AacAudioPlayer` logs; `audio_flinger` active track | check type 97 routing and the separate audio sequence set |
| No mic permission | `adb shell pm grant ... RECORD_AUDIO` | grant/request at runtime |

## 7. File map

| Path | Role |
|---|---|
| `aiwit-viewer/.../data/AacAudioPlayer.kt` | AAC-LC/ADTS MediaCodec decoder + AudioTrack |
| `aiwit-viewer/.../data/AmrWbEncoder.kt` | MediaCodec AMR-WB encoder |
| `aiwit-viewer/.../data/TalkbackSender.kt` | AudioRecord, RTP PT 98, test tone |
| `aiwit-viewer/.../data/LiveSession.kt` | type 97 routing, `setTalkback`, test tone |
| `aiwit-viewer/.../ui/CameraDetailScreen.kt` | push-to-talk button |
| `aiwit-viewer/.../MainActivity.kt` | RECORD_AUDIO, talkback callback, tone broadcast |
| `backend/app/relay.py` | `_handle_speak`, speaker-socket learning, verbatim forwarding |
| `/etc/ciapp_early_patch.sh` (camera) | rcS watcher: TLS/standby patches, audio gates |
| `/etc/ciapp_wrap` (camera) | tmpfs wrapper: blocking TLS, standby/MCU NOPs |
