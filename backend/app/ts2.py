"""AIWIT .ts2 clip parsing, decryption and MP4 conversion.

The .ts2 container is a sequence of records:

    u32 magic 0x1c021dd1 (bytes d1 1d xx 1c; xx = 1 video, 2 audio, 5 keyframe)
    u32 pts
    u32 payload length
    16 bytes stream metadata
    payload, AES-128-CBC encrypted, key = IV = recording key, zero-padded to 16

Video payloads are H.264/H.265 Annex-B NALs; audio payloads are AAC ADTS.
The camera normally uses the per-recording ``pk`` as the AES key, but after
some reboots it records with an all-zero key.  Both are tried automatically.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import shutil
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except ImportError:  # pragma: no cover - handled by the CLI
    Cipher = algorithms = modes = None  # type: ignore[assignment]

log = logging.getLogger("aiwit.ts2")

MAGIC_MASK = 0xFFFF
MAGIC = 0x1DD1
HEADER_SIZE = 28
ZERO_KEY = b"\x00" * 16


class Ts2Error(Exception):
    """Raised when a .ts2 file cannot be parsed or decrypted."""


@dataclass(frozen=True)
class Ts2Clip:
    video: bytes
    audio: bytes
    key: bytes
    frames: int
    keyframes: int
    codec: str
    max_pts: int


def _expand_key(raw: bytes) -> list[bytes]:
    """Return plausible 16-byte AES keys for a camera-reported pk."""
    if len(raw) == 16:
        return [raw]
    if len(raw) == 8:
        # The camera has used both forms over time.
        return [raw + b"\x00" * 8, raw * 2, raw + b" " * 8]
    if len(raw) < 16:
        return [raw + b"\x00" * (16 - len(raw)),
                raw + b" " * (16 - len(raw))]
    return [raw[:16], hashlib.md5(raw).digest()]


def key_candidates(values: Iterable[str] = ()) -> list[bytes]:
    """Build an ordered list of AES keys to try for a clip.

    The all-zero key goes first because the current camera firmware records
    PIR clips before it receives a session key, leaving its key buffer zeroed.
    """
    keys: list[bytes] = [ZERO_KEY]
    for value in values:
        value = (value or "").strip()
        if not value:
            continue
        try:
            if value.lower().startswith("hex:"):
                raw = bytes.fromhex(value[4:])
            elif value.lower() == "zero":
                raw = ZERO_KEY
            else:
                raw = value.encode("ascii")
        except (ValueError, UnicodeEncodeError):
            continue
        for key in _expand_key(raw):
            if key not in keys:
                keys.append(key)
    return keys


def _decrypt(payload: bytes, key: bytes) -> bytes:
    assert Cipher is not None, "cryptography is required"
    decryptor = Cipher(algorithms.AES(key), modes.CBC(key)).decryptor()
    return decryptor.update(payload) + decryptor.finalize()


def _first_nal(video: bytes) -> int:
    idx = video.find(b"\x00\x00\x00\x01")
    if idx >= 0:
        return idx + 4
    idx = video.find(b"\x00\x00\x01")
    return idx + 3 if idx >= 0 else -1


def _has_start_code(video: bytes) -> bool:
    return _first_nal(video) >= 0


def _codec(video: bytes) -> str:
    nal_at = _first_nal(video)
    if nal_at < 0 or nal_at >= len(video):
        return "hevc"
    nal = video[nal_at]
    if (nal & 0x1F) in (7, 8):  # H.264 SPS/PPS
        return "h264"
    return "hevc"


def _audio_is_adts(audio: bytes) -> bool:
    return len(audio) >= 2 and audio[0] == 0xFF and (audio[1] & 0xF6) == 0xF0


def parse_ts2(path: Path, key: bytes) -> Ts2Clip:
    assert len(key) == 16, "AES key must be 16 bytes"
    data = path.read_bytes()
    video = bytearray()
    audio = bytearray()
    frames = 0
    keyframes = 0
    max_pts = 0
    off = 0
    while off + HEADER_SIZE <= len(data):
        magic = struct.unpack_from("<I", data, off)[0]
        if magic & MAGIC_MASK != MAGIC:
            raise Ts2Error(f"bad frame magic at offset {off}: {magic:#x}")
        typ = data[off + 2]
        pts = struct.unpack_from("<I", data, off + 4)[0]
        length = struct.unpack_from("<I", data, off + 8)[0]
        padded = (length + 15) // 16 * 16
        end = off + HEADER_SIZE + padded
        if length <= 0 or end > len(data):
            raise Ts2Error(f"truncated frame at offset {off}")
        plain = _decrypt(data[off + HEADER_SIZE:end], key)[:length]
        if typ in (1, 5):
            video += plain
            if typ == 5:
                keyframes += 1
        elif typ == 2:
            audio += plain
        frames += 1
        max_pts = max(max_pts, pts)
        off = end
    if off != len(data):
        raise Ts2Error(f"{len(data) - off} trailing bytes after last frame")
    if not video:
        raise Ts2Error("no video frames found")
    if not _has_start_code(video):
        raise Ts2Error("decrypted video has no Annex-B start code")
    codec = _codec(video)
    if codec == "hevc":
        # HEVC keyframe start should contain a VPS/SPS/PPS NAL.
        nal_at = _first_nal(video)
        if nal_at < 0 or (video[nal_at] >> 1) & 0x3F not in (32, 33, 34):
            raise Ts2Error("decrypted video is not HEVC VPS/SPS/PPS")
    if audio and not _audio_is_adts(audio):
        log.warning("%s: dropping non-ADTS audio stream", path.name)
        audio = bytearray()
    return Ts2Clip(
        video=bytes(video),
        audio=bytes(audio),
        key=key,
        frames=frames,
        keyframes=keyframes,
        codec=codec,
        max_pts=max_pts,
    )


def parse_with_candidates(path: Path, values: Iterable[str] = ()) -> Ts2Clip:
    last_error: Exception | None = None
    for key in key_candidates(values):
        try:
            return parse_ts2(path, key)
        except Ts2Error as exc:
            last_error = exc
    raise Ts2Error(str(last_error) if last_error else "no usable decryption key")


def probe_duration_ms(path: Path) -> int:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=60, check=True,
        )
        return int(round(float(result.stdout.strip()) * 1000))
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def convert_to_mp4(clip: Ts2Clip, output: Path, fps: float = 20.0,
                   video_only: bool = False) -> bool:
    """Remux/transcode a parsed clip to a portable H.264/AAC MP4.

    Returns True when audio was kept, False when the clip was written
    video-only (malformed AAC from older firmware).
    """
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="ts2conv-"))
    video_path = tmp / ("video.h264" if clip.codec == "h264" else "video.h265")
    video_path.write_bytes(clip.video)
    audio_path = tmp / "audio.aac"
    keep_audio = bool(clip.audio) and not video_only
    if keep_audio:
        audio_path.write_bytes(clip.audio)

    def run(with_audio: bool) -> subprocess.CompletedProcess[str]:
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", clip.codec, "-r", str(fps), "-i", str(video_path),
        ]
        if with_audio:
            cmd += ["-f", "aac", "-i", str(audio_path)]
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-pix_fmt", "yuv420p"]
        if with_audio:
            cmd += ["-c:a", "aac", "-b:a", "64k", "-shortest"]
        else:
            cmd += ["-an"]
        cmd += ["-movflags", "+faststart", str(output)]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=900)

    try:
        if keep_audio:
            result = run(True)
            if result.returncode != 0:
                log.warning("audio conversion failed (%s); retrying video-only",
                            result.stderr.strip().splitlines()[-1:] or "unknown")
                keep_audio = False
        else:
            result = run(False)
        if not keep_audio and result.returncode != 0:
            result = run(False)
        if result.returncode != 0:
            raise Ts2Error(
                "ffmpeg failed: " + (result.stderr.strip() or "unknown error")
            )
        if not output.is_file() or output.stat().st_size == 0:
            raise Ts2Error("ffmpeg produced no output")
        return keep_audio
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _cli() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("pk_or_output", help="pk (input pk output) or output path")
    parser.add_argument("output", type=Path, nargs="?")
    parser.add_argument("--pk", action="append", default=[],
                        help="additional camera recording key (repeatable)")
    parser.add_argument("--key-hex", action="append", default=[],
                        help="raw 16-byte AES key as 32 hex chars (repeatable)")
    parser.add_argument("--fps", type=float, default=20.0)
    parser.add_argument("--video-only", action="store_true")
    args = parser.parse_args()

    if args.output is None:
        output = Path(args.pk_or_output)
        values = list(args.pk)
    else:
        output = args.output
        values = [args.pk_or_output, *args.pk]
    values += ["hex:" + value for value in args.key_hex]

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    clip = parse_with_candidates(args.input, values)
    label = "zero" if clip.key == ZERO_KEY else clip.key.hex()
    print(f"[*] {args.input}: key={label} codec={clip.codec} "
          f"frames={clip.frames} keyframes={clip.keyframes} "
          f"video={len(clip.video)} audio={len(clip.audio)}")
    keep_audio = convert_to_mp4(clip, output, fps=args.fps,
                                video_only=args.video_only)
    duration = probe_duration_ms(output)
    print(f"[+] wrote {output} ({output.stat().st_size} bytes, "
          f"{duration} ms, audio={'yes' if keep_audio else 'no'})")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(_cli())
    except (Ts2Error, OSError) as exc:
        print(f"[-] {exc}", file=sys.stderr)
        raise SystemExit(1)
