#!/usr/bin/env python3
"""Convert an AIWIT .ts2 clip to a standard MP4.

The .ts2 container is not MPEG-TS.  It is a sequence of records:

    u32 magic 0x1c021dd1 (bytes d1 1d xx 1c; xx = 1 video, 2 audio, 5 keyframe)
    u32 pts
    u32 payload length
    16 bytes stream metadata
    payload, AES-128-CBC encrypted, key = pk, IV = pk, zero-padded to 16

Video payloads are H.264/H.265 Annex-B NALs; audio payloads are AAC ADTS.
The script decrypts them and remuxes with ffmpeg.

Usage:
    python3 backend/scripts/convert_ts2.py INPUT.ts2 PK OUTPUT.mp4

Requires host `cryptography` (or `pip install cryptography`) and `ffmpeg`.
"""

from __future__ import annotations

import argparse
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except ImportError:  # pragma: no cover
    print("[-] missing dependency: pip install cryptography", file=sys.stderr)
    raise SystemExit(1)

MAGIC_MASK = 0xFFFF
MAGIC = 0x1DD1
HEADER_SIZE = 28


def _decrypt(payload: bytes, key: bytes) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.CBC(key))
    decryptor = cipher.decryptor()
    return decryptor.update(payload) + decryptor.finalize()


def _extract(ts2: Path, pk: str) -> tuple[bytes, bytes, int]:
    data = ts2.read_bytes()
    key = pk.encode("ascii")
    if len(key) != 16:
        raise ValueError(f"pk must be exactly 16 ASCII bytes, got {len(key)}")
    video = bytearray()
    audio = bytearray()
    off = 0
    frames = 0
    keyframes = 0
    while off + HEADER_SIZE <= len(data):
        magic = struct.unpack_from("<I", data, off)[0]
        typ = data[off + 2]
        pts = struct.unpack_from("<I", data, off + 4)[0]
        length = struct.unpack_from("<I", data, off + 8)[0]
        if magic & MAGIC_MASK != MAGIC:
            raise ValueError(f"bad frame magic at offset {off}: {magic:#x}")
        padded = (length + 15) // 16 * 16
        payload = data[off + HEADER_SIZE:off + HEADER_SIZE + padded]
        if len(payload) < padded:
            raise ValueError(f"truncated frame at offset {off}")
        plain = _decrypt(payload, key)[:length]
        if typ in (1, 5):
            video += plain
            if typ == 5:
                keyframes += 1
        elif typ == 2:
            audio += plain
        frames += 1
        off += HEADER_SIZE + padded
    if not video:
        raise ValueError("no video frames found")
    return bytes(video), bytes(audio), keyframes


def _codec(video: bytes) -> str:
    # Find the first Annex-B start code and inspect the NAL unit type.
    idx = video.find(b"\x00\x00\x00\x01")
    if idx < 0 or idx + 5 > len(video):
        return "hevc"
    nal = video[idx + 4]
    if (nal & 0x1F) in (7, 8):  # H.264 SPS/PPS
        return "h264"
    return "hevc"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("pk")
    parser.add_argument("output", type=Path)
    parser.add_argument("--fps", type=float, default=20.0)
    parser.add_argument("--video-only", action="store_true",
                        help="drop audio (use when the AAC stream is malformed)")
    parser.add_argument("--keep-temp", action="store_true")
    args = parser.parse_args()

    video, audio, keyframes = _extract(args.input, args.pk)
    if args.video_only:
        audio = b""
    codec = _codec(video)
    print(f"[*] {args.input}: video={len(video)} audio={len(audio)} "
          f"keyframes={keyframes} codec={codec}")

    tmp = Path(tempfile.mkdtemp(prefix="ts2conv-"))
    try:
        video_path = tmp / ("video.h264" if codec == "h264" else "video.h265")
        video_path.write_bytes(video)
        cmd = [
            "ffmpeg", "-hide_banner", "-y",
            "-f", codec, "-r", str(args.fps), "-i", str(video_path),
        ]
        if audio:
            audio_path = tmp / "audio.aac"
            audio_path.write_bytes(audio)
            cmd += ["-f", "aac", "-i", str(audio_path)]
        cmd += ["-c:v", "copy"]
        if audio:
            cmd += ["-c:a", "aac", "-b:a", "64k"]
        if codec == "hevc":
            cmd += ["-tag:v", "hvc1"]
        cmd += ["-movflags", "+faststart", str(args.output)]
        print("[*]", " ".join(cmd))
        subprocess.run(cmd, check=True)
    finally:
        if args.keep_temp:
            print(f"[*] temp kept: {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    print(f"[+] wrote {args.output} ({args.output.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
