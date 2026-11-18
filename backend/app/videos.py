"""Automatic .ts2 -> MP4 conversion for camera recordings.

The camera uploads proprietary, AES-encrypted .ts2 clips.  They cannot be
opened by ordinary video players, and the Android app's gallery only shows
portable formats.  This worker watches the local OSS bucket, waits until an
upload has settled, decrypts the clip, transcodes it to H.264/AAC MP4, keeps
the original outside the gallery bucket, and updates the Recording row.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import threading
import time
from pathlib import Path

from sqlmodel import select

from . import ts2
from .cloud import recording_time_from_name
from .config import settings
from .db import db_session, get_device_by_sn
from .models import Device, Recording
from .oss import reconcile_recordings

log = logging.getLogger("aiwit.videos")

SCAN_INTERVAL = float(os.getenv("TS2_SCAN_INTERVAL", "10"))
SETTLE_SECONDS = float(os.getenv("TS2_SETTLE_SECONDS", "20"))
RETRY_SECONDS = float(os.getenv("TS2_RETRY_SECONDS", "300"))

_EXCLUDED_BUCKETS = {"originals", "quarantine"}
_convert_lock = threading.Lock()
_failed: dict[str, tuple[tuple[float, int], float]] = {}


def _json_keys(path: Path, device: Device) -> list[str]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, TypeError):
        return []
    if isinstance(data, dict):
        entry = data.get(device.sn) or data.get(device.udid) or {}
        if isinstance(entry, dict):
            value = entry.get("pk")
            return [str(value)] if value else []
        if isinstance(entry, str):
            return [entry]
        if isinstance(entry, list):
            return [str(value) for value in entry if value]
        keys = data.get("keys")
        if isinstance(keys, list):
            return [str(value) for value in keys if value]
    if isinstance(data, list):
        return [str(value) for value in data if value]
    return []


def _key_values(db, device: Device, rel: str) -> list[str]:
    values: list[str] = []
    new_rel = rel[:-4] + ".mp4" if rel.lower().endswith(".ts2") else rel
    rows = db.exec(
        select(Recording).where(Recording.device_id == device.id)
    ).all()
    for row in rows:
        if row.file_name in (rel, new_rel) and row.pk:
            values.append(row.pk)
    for name in ("recording_pk.json", "last_pk.json", "ts2_keys.json"):
        values.extend(_json_keys(settings.data_dir / name, device))
    # Preserve order but drop duplicates.
    return list(dict.fromkeys(values))


def _original_path(bucket: str, rel: str) -> Path:
    parts = Path(rel).parts
    # rel is <sn>/<YYYYMMDD>/<file>.ts2
    tail = Path(*parts[1:]) if len(parts) > 1 else Path(parts[-1])
    target = settings.oss_dir / "originals" / parts[0] / tail
    if target.exists():
        target = target.with_name(
            f"{target.stem}.{int(time.time())}{target.suffix}"
        )
    return target


def _update_recording(db, device: Device, bucket: str, rel: str,
                      out_path: Path, duration_ms: int) -> None:
    new_rel = rel[:-4] + ".mp4" if rel.lower().endswith(".ts2") else rel
    rows = db.exec(
        select(Recording).where(Recording.device_id == device.id)
    ).all()
    matches = [row for row in rows if row.file_name in (rel, new_rel)]
    target = next((row for row in matches if row.file_name == new_rel), None)
    if target is None:
        target = next((row for row in matches if row.file_name == rel), None)
    if target is None:
        target = Recording(
            device_id=device.id or 0,
            file_name=new_rel,
            bucket=bucket,
            endpoint=device.endpoint,
            oss_from_id=device.oss_from_id,
            length=0,
            duration=duration_ms,
            type="PIR",
            pk="",
            time=recording_time_from_name(new_rel),
        )
        db.add(target)
    else:
        target.file_name = new_rel
        target.bucket = bucket
        target.endpoint = device.endpoint
        target.oss_from_id = device.oss_from_id
        target.pk = ""
        target.duration = duration_ms
        if not target.time or target.time.startswith("1970-01-01"):
            target.time = recording_time_from_name(new_rel)
        db.add(target)
    for row in matches:
        if row is not target:
            db.delete(row)
    target.length = out_path.stat().st_size
    target.duration = duration_ms
    db.add(target)
    db.commit()


def _convert_file(path: Path) -> bool:
    bucket = path.relative_to(settings.oss_dir).parts[0]
    root = settings.oss_dir / bucket
    rel = path.relative_to(root).as_posix()
    sn = rel.split("/", 1)[0]
    out_path = path.with_suffix(".mp4")

    with db_session() as db:
        device = get_device_by_sn(db, sn)
        if device is None:
            # The device row normally exists before the first upload.  Leave
            # the file in place and let the next scan try again.
            return False
        reconcile_recordings(db, device)
        values = _key_values(db, device, rel)

        if out_path.is_file() and out_path.stat().st_size > 0:
            # A previous run converted the clip but did not get to move the
            # original (for example, after a crash).
            duration = ts2.probe_duration_ms(out_path) or 20000
        else:
            clip = ts2.parse_with_candidates(path, values)
            tmp = path.with_name(path.stem + ".converting.mp4")
            try:
                ts2.convert_to_mp4(clip, tmp)
                duration = ts2.probe_duration_ms(tmp) or clip.max_pts or 20000
                if tmp.stat().st_size == 0:
                    raise ts2.Ts2Error("converted file is empty")
                tmp.replace(out_path)
            finally:
                tmp.unlink(missing_ok=True)
            log.info(
                "converted %s -> %s (%s key, %d ms, %d bytes)",
                rel, out_path.name,
                "zero" if clip.key == ts2.ZERO_KEY else "recording-pk",
                duration, out_path.stat().st_size,
            )

        original = _original_path(bucket, rel)
        original.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(original))
        _update_recording(db, device, bucket, rel, out_path, duration)
    return True


def convert_pending() -> int:
    """Convert every settled .ts2 in the gallery buckets.

    Returns the number of clips converted in this pass.
    """
    if not _convert_lock.acquire(blocking=False):
        return 0
    converted = 0
    try:
        if not settings.oss_dir.is_dir():
            return 0
        now = time.time()
        for bucket_dir in sorted(settings.oss_dir.iterdir()):
            if not bucket_dir.is_dir() or bucket_dir.name in _EXCLUDED_BUCKETS:
                continue
            for path in sorted(bucket_dir.rglob("*.ts2")):
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if now - stat.st_mtime < SETTLE_SECONDS:
                    continue
                signature = (stat.st_mtime, stat.st_size)
                previous = _failed.get(str(path))
                if (previous and previous[0] == signature
                        and now - previous[1] < RETRY_SECONDS):
                    continue
                try:
                    if _convert_file(path):
                        converted += 1
                        _failed.pop(str(path), None)
                except Exception as exc:  # one bad clip must not stop the scan
                    _failed[str(path)] = (signature, now)
                    log.warning("cannot convert %s: %s", path, exc)
        return converted
    finally:
        _convert_lock.release()


async def conversion_loop() -> None:
    """Background task started from the FastAPI lifespan."""
    await asyncio.sleep(3)
    while True:
        try:
            count = await asyncio.to_thread(convert_pending)
            if count:
                log.info("converted %d new camera clip(s)", count)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("ts2 conversion pass failed")
        await asyncio.sleep(SCAN_INTERVAL)
