"""FastAPI implementation of the AIWIT/GDXP cloud used by the camera.

Run behind Caddy (HTTP :80 / HTTPS :443) and expose:
  * REST API for the Android viewer and the camera
  * a fake Alibaba OSS endpoint for camera uploads
  * TLS command server (8891 / 9307)
  * UDP video relay (30000+)
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlmodel import select

from .cloud import (
    cloud_config,
    device_to_dict,
    extract_udid,
    find_pairing_key,
    oss_config_response,
    qr_register_response,
    recording_to_dict,
    sts_token_response,
)
from .cmd_server import CmdServer
from .config import settings
from .db import (
    consume_pairing_key,
    create_auth_session,
    db_session,
    ensure_device,
    get_device_by_sn,
    get_device_by_udid,
    get_or_seed_user,
    get_user,
    init_db,
    resolve_session,
)
from .models import Device, PairingKey, Recording, User
from .oss import (file_response, handle_oss, reconcile_recordings,
                  record_file_notification, sync_recording)
from .relay import UdpRelay
from .security import hash_password, new_pairing_key
from .videos import conversion_loop

log = logging.getLogger("aiwit.api")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    relay = UdpRelay()
    await relay.start()
    cmd = CmdServer(relay)
    await cmd.start()
    app.state.relay = relay
    app.state.cmd = cmd
    converter = asyncio.create_task(conversion_loop())
    app.state.converter = converter
    log.info("backend ready: public=%s cmd=%s/%s",
             settings.public_ip, settings.cmd_port, settings.camera_cmd_port)
    try:
        yield
    finally:
        converter.cancel()
        with suppress(asyncio.CancelledError):
            await converter
        await cmd.stop()
        await relay.stop()


app = FastAPI(title="AIWIT local backend", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def normalize_path(request: Request, call_next):
    path = request.scope.get("path", "")
    if path.startswith("//"):
        request.scope["path"] = "/" + path.lstrip("/")
    return await call_next(request)


def _ok(content: Any = None, msg: str = "") -> JSONResponse:
    return JSONResponse({"resultCode": 0, "msg": msg, "content": content})


def _fail(code: int = 1, msg: str = "", content: Any = None) -> JSONResponse:
    return JSONResponse({"resultCode": code, "msg": msg, "content": content if content is not None else []})


def _decode(value: str | None) -> str:
    # The vendor app URL-encodes credentials itself and OkHttp encodes the
    # form again; accept one or two extra decoding passes.
    text = value or ""
    for _ in range(2):
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    return text


async def _form(request: Request) -> dict[str, str]:
    form = await request.form()
    return {key: str(value) for key, value in form.items()}


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "public_host": settings.public_host,
        "public_ip": settings.public_ip,
        "cmd_port": settings.cmd_port,
        "camera_cmd_port": settings.camera_cmd_port,
        "time": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/")
def root() -> dict[str, Any]:
    return health()


# ---------------------------------------------------------------------------
# Android viewer REST API
# ---------------------------------------------------------------------------


@app.post("/app_group/login")
async def app_login(request: Request):
    form = await _form(request)
    username = _decode(form.get("username"))
    password = _decode(form.get("password"))
    app_sn = form.get("appSn") or form.get("app_sn") or ""
    if not username or not password:
        return _fail(10001, "missing username/password")

    with db_session() as db:
        user = get_user(db, username)
        if user is None:
            # Local backend: first login creates the account.
            user = User(username=username, password_hash=hash_password(password))
            db.add(user)
            db.commit()
            db.refresh(user)
        elif user.password_hash != hash_password(password):
            return _fail(10002, "bad credentials")
        session = create_auth_session(db, user, app_sn=app_sn)
        return _ok({
            "session_id": session.token,
            "username": user.username,
            "uid": user.id,
            "master": 1,
        })


@app.get("/app_group/list_v2/{session_id}/{app_sn}")
@app.get("/app_group/list_v2/{session_id}")
@app.get("/list_v7/{session_id}/{app_sn}")
@app.get("/list_v7/{session_id}")
def list_devices(session_id: str, app_sn: str = ""):
    with db_session() as db:
        session = resolve_session(db, session_id)
        if session is None:
            return _fail(10004, "invalid session")
        devices = db.exec(select(Device).where(Device.user_id == session.user_id)).all()
        return _ok({
            "list": [device_to_dict(device) for device in devices],
            "config": cloud_config(),
        })


@app.get("/oss_get_files_v11/{session_id}/{date}/{sn}/{a}/{b}/{c}")
def list_recordings(session_id: str, date: str, sn: str, a: str = "", b: str = "", c: str = ""):
    with db_session() as db:
        session = resolve_session(db, session_id)
        if session is None:
            return _fail(10004, "invalid session")
        device = get_device_by_sn(db, sn) or get_device_by_udid(db, sn)
        if device is None or device.user_id != session.user_id:
            return _ok({"items": [], "item_max_page": 0, "item_count": 0, "item_date": 0})
        reconcile_recordings(db, device)
        recordings = db.exec(
            select(Recording).where(Recording.device_id == device.id)
        ).all()
        # date is YYYYMMDD.  Return only that day's playable videos; the
        # camera's proprietary .ts2 files are deliberately excluded because
        # they need the per-session pk and are not portable to other apps.
        wanted = f"{date[0:4]}-{date[4:6]}-{date[6:8]}" if len(date) == 8 else date
        video_suffixes = (".mp4", ".m4v", ".ts", ".mkv")
        items = [
            recording_to_dict(r, device)
            for r in recordings
            if (not wanted or r.time.startswith(wanted))
            and r.file_name.lower().endswith(video_suffixes)
        ]
        items.sort(key=lambda item: item.get("time", ""), reverse=True)
        return _ok({
            "items": items,
            "item_max_page": 1,
            "item_count": len(items),
            "item_date": 0,
        })


@app.get("/sts/token/{session_id}/{endpoint}/{oss_from_id}")
def sts_token(session_id: str, endpoint: str, oss_from_id: str):
    with db_session() as db:
        if resolve_session(db, session_id) is None:
            return _fail(10004, "invalid session")
    try:
        oid = int(oss_from_id)
    except ValueError:
        oid = settings.oss_from_id
    return _ok(sts_token_response(oid))


@app.post("/device_register")
async def device_register(request: Request):
    form = await _form(request)
    session_id = form.get("sessionId") or form.get("session_id") or ""
    app_sn = form.get("appSn") or form.get("app_sn") or ""
    device_name = form.get("deviceName") or form.get("device_name") or "Camera"
    timezone_name = form.get("timezone") or settings.timezone
    with db_session() as db:
        session = resolve_session(db, session_id)
        if session is None:
            return _fail(10004, "invalid session")
        key = new_pairing_key()
        while db.get(PairingKey, key) is not None:
            key = new_pairing_key()
        pairing = PairingKey(
            key=key,
            user_id=session.user_id,
            app_sn=app_sn,
            device_name=device_name,
            timezone=timezone_name,
            lat=form.get("lat", "0"),
            lng=form.get("lng", "0"),
            expires_at=datetime.now(timezone.utc)
            + timedelta(seconds=settings.pairing_ttl_seconds),
        )
        db.add(pairing)
        db.commit()
        return _ok({"qrKey": key})


@app.get("/device_wifi_register_result_v2")
@app.get("/device_wifi_register_result")
def device_register_result(rcode: str = ""):
    with db_session() as db:
        pairing = db.get(PairingKey, rcode) if rcode else None
        if pairing is None:
            return _fail(99, "unknown or expired qrKey")
        if not pairing.used or pairing.device_id is None:
            return _fail(99, "waiting for camera")
        device = db.get(Device, pairing.device_id)
        if device is None:
            return _fail(99, "device missing")
        return _ok([device_to_dict(device)])


# ---------------------------------------------------------------------------
# Camera REST API
# ---------------------------------------------------------------------------


@app.get("/device_check/{udid}")
@app.get("/device_check")
def device_check(udid: str = ""):
    with db_session() as db:
        device = get_device_by_udid(db, udid) or get_device_by_sn(db, udid)
        if device is None:
            user = get_or_seed_user(db)
            device = ensure_device(
                db, user_id=user.id or 0, sn=udid or "EKDB-UNBOUND",
                udid=udid, name="Camera",
            )
        device.state = 1
        device.last_seen = datetime.now(timezone.utc)
        db.add(device)
        db.commit()
    # The firmware's CHECK_SERVER_IP command is sent to /device_check/<udid>
    # and expects the server map, not a device list.
    return _ok(cloud_config())


@app.get("/check_server_ip")
@app.get("/check_server_ip/")
@app.get("/server_config")
@app.get("/server_config/")
def check_server_ip():
    return _ok(cloud_config())


@app.api_route("/device_wifi_register_v2", methods=["GET", "POST"])
@app.api_route("/device_wifi_register_v2/", methods=["GET", "POST"])
def device_wifi_register_root():
    return _ok(qr_register_response())


@app.api_route("/device_wifi_register_v2/{rest:path}",
               methods=["GET", "POST"])
async def device_wifi_register(rest: str, request: Request):
    parts = [part for part in rest.split("/") if part]
    query = dict(request.query_params)
    with db_session() as db:
        all_keys = db.exec(select(PairingKey)).all()
        key = find_pairing_key(parts, query, {pair.key for pair in all_keys})
        pairing = consume_pairing_key(db, key) if key else None
        if key and pairing is None:
            return _fail(10001, "expired or unknown qrKey")

        udid = extract_udid(parts, query)
        if pairing is not None and pairing.used:
            # Idempotent retry from the same camera is allowed; a different
            # camera reusing the same QR key is rejected.
            existing = db.get(Device, pairing.device_id) if pairing.device_id else None
            if existing is not None and (not udid or udid in (existing.udid, existing.sn)):
                return _ok(qr_register_response())
            return _fail(10001, "qrKey already used")

        if pairing is not None:
            user_id = pairing.user_id
            device_name = pairing.device_name
            timezone_name = pairing.timezone
        else:
            user = get_or_seed_user(db)
            user_id = user.id or 0
            device_name = "Camera"
            timezone_name = settings.timezone

        if not udid:
            udid = "EKDB-" + secrets.token_hex(8).upper()
        device = ensure_device(
            db, user_id=user_id, sn=udid, udid=udid,
            name=device_name, timezone_name=timezone_name,
        )
        if pairing is not None:
            pairing.used = True
            pairing.device_id = device.id
            db.add(pairing)
            db.commit()
        return _ok(qr_register_response())


@app.api_route("/device_set_wifi/{rest:path}", methods=["GET", "POST"])
@app.api_route("/device_edit_network/{rest:path}", methods=["GET", "POST"])
def device_wifi_ack(rest: str):
    return _ok([])


@app.api_route("/device_update_battery_level_v2/{rest:path}",
               methods=["GET", "POST"])
@app.api_route("/device_update_battery_level_v3/{rest:path}",
               methods=["GET", "POST"])
def device_battery(rest: str):
    parts = [part for part in rest.split("/") if part]
    for part in reversed(parts):
        if part.isdigit():
            level = int(part)
            with db_session() as db:
                device = get_device_by_udid(db, extract_udid(parts)) if extract_udid(parts) else None
                if device is not None:
                    device.battery_level = level
                    device.last_seen = datetime.now(timezone.utc)
                    db.add(device)
                    db.commit()
            break
    return _ok([])


@app.api_route("/device_update_version_v2/{rest:path}", methods=["GET", "POST"])
def device_version(rest: str):
    parts = [part for part in rest.split("/") if part]
    udid = extract_udid(parts)
    if udid:
        with db_session() as db:
            device = get_device_by_udid(db, udid) or get_device_by_sn(db, udid)
            if device is not None:
                for part in parts:
                    if part.startswith(("V", "v")) or part.count(".") >= 1:
                        device.firmware_ver = part
                        break
                db.add(device)
                db.commit()
    return _ok([])


@app.get("/get_oss_config_v3/{udid}")
@app.get("/get_oss_config_v3")
def get_oss_config(udid: str = ""):
    return _ok(oss_config_response())


@app.get("/device_ota_latest/{udid}")
@app.get("/device_ota_latest")
def device_ota(udid: str = ""):
    return _ok([])


@app.api_route("/oss_sync_file_v6", methods=["GET", "POST"])
@app.api_route("/oss_sync_file_v6/", methods=["GET", "POST"])
def oss_sync_file_v6(request: Request):
    query = dict(request.query_params)
    with db_session() as db:
        sync_recording(db, query)
    return _ok([])


@app.get("/file_notification")
@app.get("/file_notification/")
def file_notification(request: Request):
    query = dict(request.query_params)
    with db_session() as db:
        record_file_notification(db, query)
    return _ok([])


@app.api_route("/device_replenish_v3/{rest:path}", methods=["GET", "POST"])
def device_replenish(rest: str = ""):
    # Part of the QR registration sequence on some ciapp builds; it expects
    # the server/OSS map just like DEV_REGISTER_QR.
    return _ok(qr_register_response())


@app.api_route("/check_chip/{rest:path}", methods=["GET", "POST"])
@app.api_route("/check_chipid/{rest:path}", methods=["GET", "POST"])
@app.api_route("/device_sdcard_missed_accept/{rest:path}", methods=["GET", "POST"])
@app.api_route("/set_led_state/{rest:path}", methods=["GET", "POST"])
def generic_camera_ok(rest: str = ""):
    return _ok([])


# ---------------------------------------------------------------------------
# OSS + catch-all
# ---------------------------------------------------------------------------


@app.get("/media/{bucket}/{path:path}")
def media_file(bucket: str, path: str, request: Request):
    """Direct media URL used by the local aiwit-viewer build.

    This avoids Android's need to resolve `bucket.endpoint` OSS hostnames.
    Supports HTTP Range so the viewer's seek path works.
    """
    return file_response(bucket, path, request.headers.get("range"))


@app.api_route("/{path:path}",
               methods=["GET", "HEAD", "PUT", "POST", "DELETE"])
async def catch_all(request: Request, path: str):
    host = request.headers.get("host", "").split(":")[0].lower()
    if "aliyuncs.com" in host or request.method in ("PUT", "DELETE"):
        return await handle_oss(request, path)
    if path.startswith(("check_server", "server_config")):
        return _ok(cloud_config())
    if path.startswith("get_oss_config"):
        return _ok(oss_config_response())
    if request.method in ("GET", "HEAD"):
        # Unknown cloud GET: keep the camera's HTTP client happy.
        return _ok([])
    return _ok([])
