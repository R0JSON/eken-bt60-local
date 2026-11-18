"""Minimal OSS-compatible object store used by the camera.

The camera uploads recordings with the Alibaba OSS SDK:
  PUT  /20261111/2307/<event>.jpg
  POST /<sn>/20261111/<event>.ts2?append&position=N
and later reports metadata through /oss_sync_file_v6.

We do not verify OSS signatures; the camera's OSS client only needs a working
endpoint. Files are stored below OSS_DIR/<bucket>/<key>.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlmodel import Session as SQLSession, select

from .config import settings
from .db import ensure_device, get_device_by_sn, get_device_by_udid, get_or_seed_user
from .models import Device, Event, Recording, utcnow
from .cloud import recording_time_from_name


def _host(request: Request) -> str:
    return request.headers.get("host", "").split(":")[0].lower()


def bucket_from_host(host: str) -> str:
    # de1-aiwit-file-push.oss-eu-central-1.aliyuncs.com
    if host.startswith(settings.oss_file_push_bucket + "."):
        return settings.oss_file_push_bucket
    if host.startswith(settings.oss_bucket + "."):
        return settings.oss_bucket
    first = host.split(".", 1)[0]
    return first or settings.oss_bucket


def _safe_key(path: str) -> str:
    key = path.lstrip("/")
    parts = [p for p in key.split("/") if p not in ("", ".", "..")]
    return "/".join(parts)


def _local_path(bucket: str, key: str) -> Path:
    root = settings.oss_dir.resolve()
    target = (root / bucket / key).resolve()
    if root not in target.parents and target != root:
        raise ValueError("path traversal")
    return target


def _etag(data: bytes) -> str:
    return '"' + hashlib.md5(data).hexdigest().upper() + '"'


def _response_headers(data: bytes | None = None) -> dict[str, str]:
    headers = {
        "x-oss-request-id": hashlib.sha1((data or b"").__repr__().encode()).hexdigest()[:16],
        "Server": "AliyunOSS",
    }
    if data is not None:
        headers["ETag"] = _etag(data)
    return headers


def file_response(bucket: str, key: str, range_header: str | None = None) -> Response:
    target = _local_path(bucket, _safe_key(key))
    if not target.is_file():
        return Response(status_code=404, content=b"Not Found")
    media_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    size = target.stat().st_size
    if range_header and range_header.startswith("bytes="):
        try:
            spec = range_header.removeprefix("bytes=").split(",", 1)[0]
            start_s, end_s = spec.split("-", 1)
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else size - 1
            start = max(0, min(start, size - 1))
            end = max(start, min(end, size - 1))
            with target.open("rb") as fh:
                fh.seek(start)
                data = fh.read(end - start + 1)
            return Response(
                content=data,
                status_code=206,
                media_type=media_type,
                headers={
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {start}-{end}/{size}",
                    "Content-Length": str(len(data)),
                },
            )
        except (ValueError, OSError):
            pass
    return FileResponse(
        target,
        media_type=media_type,
        headers={"Accept-Ranges": "bytes"},
    )


async def handle_oss(request: Request, path: str) -> Response:
    bucket = bucket_from_host(_host(request))
    key = _safe_key(path)
    if not key:
        return JSONResponse({"resultCode": 0, "msg": "", "content": []})

    method = request.method.upper()
    if method in ("PUT", "POST"):
        body = await request.body()
        target = _local_path(bucket, key)
        target.parent.mkdir(parents=True, exist_ok=True)
        position = request.query_params.get("position")
        next_position: int | None = None
        if method == "POST" and position is not None:
            try:
                pos = max(0, int(position))
            except ValueError:
                pos = 0
            current_size = target.stat().st_size if target.exists() else 0
            # The camera's OSS append client relies on the
            # x-oss-next-append-position response header. If it sends a stale
            # position (commonly 0 on the first request), appending at EOF is
            # safer than overwriting the previous chunks.
            if pos != current_size:
                pos = current_size
            with target.open("r+b" if target.exists() else "w+b") as fh:
                fh.seek(pos)
                fh.write(body)
            next_position = pos + len(body)
        else:
            target.write_bytes(body)
        headers = _response_headers(body)
        if next_position is not None:
            headers["x-oss-next-append-position"] = str(next_position)
        return Response(
            status_code=200,
            content=b"",
            headers=headers,
        )

    if method in ("GET", "HEAD"):
        target = _local_path(bucket, key)
        if not target.is_file():
            return Response(status_code=404, content=b"Not Found")
        if method == "HEAD":
            return Response(
                status_code=200,
                headers={
                    "Content-Length": str(target.stat().st_size),
                    "Content-Type": mimetypes.guess_type(str(target))[0]
                    or "application/octet-stream",
                },
            )
        return file_response(bucket, key, request.headers.get("range"))

    if method == "DELETE":
        target = _local_path(bucket, key)
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        return Response(status_code=204)

    return Response(status_code=405)


def _device_for_sync(db: SQLSession, query: dict[str, str]) -> Device:
    sn = query.get("deviceFromId", "") or query.get("sn", "")
    # deviceFromId is normally the numeric OSS from-id, not the SN; prefer
    # the fileName prefix (EKDB_...) or the explicit udid.
    file_name = query.get("fileName", "")
    candidates = [file_name, query.get("udid", "")]
    device = None
    for candidate in candidates:
        if not candidate:
            continue
        for part in candidate.replace("?", "/").split("/"):
            if part.startswith("EKDB_"):
                device = get_device_by_sn(db, part) or get_device_by_udid(db, part)
                if device:
                    break
        if device:
            break
    if device is None and sn and not sn.isdigit():
        device = get_device_by_sn(db, sn) or get_device_by_udid(db, sn)
    if device is None:
        user = get_or_seed_user(db)
        # Last-resort bucket for development when the camera has not yet
        # completed QR registration.
        device = ensure_device(
            db,
            user_id=user.id or 0,
            sn="EKDB-UNBOUND",
            udid="EKDB-UNBOUND",
            name="Camera",
        )
    device.state = 1
    device.last_seen = utcnow()
    db.add(device)
    db.commit()
    return device


def sync_recording(db: SQLSession, query: dict[str, str]) -> Recording:
    device = _device_for_sync(db, query)
    file_name = (query.get("fileName", "") or "").lstrip("/")
    bucket = query.get("bucket") or settings.oss_bucket
    # The background converter may already have replaced a .ts2 with an .mp4.
    # Late RECORD_FILEINFO/oss_sync_file_v6 reports must update that MP4 row,
    # not resurrect a hidden .ts2 entry pointing at a moved object.
    converted = False
    if file_name.lower().endswith(".ts2"):
        mp4_name = file_name[:-4] + ".mp4"
        try:
            if _local_path(bucket, _safe_key(mp4_name)).is_file():
                file_name = mp4_name
                converted = True
        except (OSError, ValueError):
            pass
    existing = db.exec(
        select(Recording).where(
            Recording.device_id == device.id,
            Recording.file_name == file_name,
        )
    ).first()
    # The camera often boots at 1970-01-01 before its clock is set, so new
    # clips are named /19700101/... even though they were recorded today.  The
    # app queries by date, so map those to the current date for listing while
    # keeping the original file name for playback.
    recorded_at = recording_time_from_name(file_name)
    if recorded_at.startswith("1970-01-01"):
        recorded_at = utcnow().strftime("%Y-%m-%d %H:%M:%S")

    if existing is None:
        existing = Recording(
            device_id=device.id or 0,
            file_name=file_name,
            bucket=bucket,
            endpoint=query.get("endpoint") or settings.oss_endpoint,
            oss_from_id=int(query.get("ossFromId", settings.oss_from_id) or settings.oss_from_id),
            length=int(query.get("length", 0) or 0),
            duration=int(float(query.get("duration", 0) or 0)),
            type=query.get("type") or "PIR",
            pk="" if converted else (query.get("pk") or ""),
            time=recorded_at,
        )
        db.add(existing)
    else:
        existing.length = int(query.get("length", existing.length) or existing.length)
        existing.duration = int(float(query.get("duration", existing.duration) or existing.duration))
        existing.type = query.get("type") or existing.type
        existing.pk = "" if converted else (query.get("pk") or existing.pk)
        if existing.time.startswith("1970-01-01"):
            existing.time = recorded_at

    # The camera reports the logical source length; for a local append upload
    # the actual object size is authoritative. This prevents the viewer from
    # waiting for bytes that were never uploaded.
    try:
        local = _local_path(bucket, _safe_key(file_name))
        if local.is_file() and local.stat().st_size > 0:
            existing.length = local.stat().st_size
    except (OSError, ValueError):
        pass

    db.add(existing)
    db.commit()
    db.refresh(existing)
    return existing


def reconcile_recordings(db: SQLSession, device: Device) -> None:
    """Create Recording rows for .ts2 files the camera uploaded but never
    reported through oss_sync_file_v6.

    This happens when cmd_server_stop times out before RECORD_FILEINFO.  The
    objects are already complete in the local OSS store, so the gallery should
    still show them.
    """
    bucket = device.bucket or settings.oss_bucket
    root = Path(settings.oss_dir) / bucket / device.sn
    if not root.is_dir():
        return
    last_pk = ""
    last_pk_ts = 0
    # PIR recordings use the key the camera had before the current preview
    # session (it starts recording at wake, then receives the new 131090 key).
    # recording_pk.json is the operator-selected recording key; last_pk.json is
    # only a fallback for clips recorded during an active live session.
    for name in ("recording_pk.json", "last_pk.json"):
        try:
            keys = json.loads((settings.data_dir / name).read_text())
            entry = keys.get(device.sn) or {}
            if entry.get("pk"):
                last_pk = str(entry["pk"])
                last_pk_ts = int(entry.get("ts") or 0)
                break
        except (OSError, ValueError, TypeError):
            continue

    known = {
        rec.file_name: rec
        for rec in db.exec(
            select(Recording).where(Recording.device_id == device.id)
        ).all()
    }
    changed = False
    now_ts = utcnow().timestamp()
    for path in sorted(root.rglob("*.ts2")):
        rel = path.relative_to(Path(settings.oss_dir) / bucket).as_posix()
        mtime = path.stat().st_mtime
        # A clip uploaded around the last preview session almost certainly
        # used that session's pk.  Old clips (days old) are left untouched.
        clip_pk = ""
        if last_pk and (now_ts - mtime) < 6 * 3600 and mtime >= last_pk_ts - 3600:
            clip_pk = last_pk
        existing = known.get(rel)
        if existing is not None:
            if not existing.pk and clip_pk:
                existing.pk = clip_pk
                db.add(existing)
                changed = True
            continue
        recorded_at = recording_time_from_name(rel)
        if recorded_at.startswith("1970-01-01"):
            recorded_at = utcnow().strftime("%Y-%m-%d %H:%M:%S")
        db.add(Recording(
            device_id=device.id or 0,
            file_name=rel,
            bucket=bucket,
            endpoint=device.endpoint,
            oss_from_id=device.oss_from_id,
            length=path.stat().st_size,
            duration=20000,
            type="PIR",
            pk=clip_pk,
            time=recorded_at,
        ))
        changed = True
    if changed:
        db.commit()


def record_file_notification(db: SQLSession, query: dict[str, str]) -> Event:
    udid = query.get("udid", "")
    device = get_device_by_udid(db, udid) or get_device_by_sn(db, udid)
    if device is None:
        user = get_or_seed_user(db)
        device = ensure_device(
            db,
            user_id=user.id or 0,
            sn=udid or "EKDB-UNBOUND",
            udid=udid,
            name="Camera",
        )
    event = Event(
        device_id=device.id or 0,
        event=query.get("event", "PIR"),
        file_name=query.get("file_name", "") or query.get("fileName", ""),
        body=str(query),
    )
    device.state = 1
    device.last_seen = utcnow()
    db.add(device)
    db.add(event)
    db.commit()
    db.refresh(event)
    return event
