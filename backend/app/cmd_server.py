"""AIWIT command channels.

Two listeners are started:
  * CMD_PORT (default 8891)  - TLS, Android app / aiwit-viewer + camera awake
  * CAMERA_CMD_PORT (9307)   - plain TCP, camera ciapp standby/keepalive

The firmware uses the high 16 bits of `cmd_server_port` / `udp_server_port` in
`/etc/ciconfig.ini` as a transport selector:
  * 2 -> TLS  (camera `cmd_server_start`, port 8891)
  * 1 -> plain TCP (camera `cmd_server_keepalive`, port 9307)

Both channels carry concatenated JSON objects.  The 9307 standby protocol is:

    camera -> {"what":131081,"uid":"...","state":2,...,"k":"0<md5>"}
    camera -> {"what":131088}\\n          (every ~1 s)
    server -> {"what":131088}\\n          (keep the camera asleep)
    server -> {"what":132000}\\n          (wake the camera)

After receiving 132000 the camera exits standby and connects to 8891, where
the normal device-login / preview-start flow runs.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import ssl
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlmodel import select

from .cloud import device_to_dict
from .config import settings
from .db import db_session, ensure_device, get_device_by_sn, get_device_by_udid, get_or_seed_user
from .models import Device
from .security import new_pk

log = logging.getLogger("aiwit.cmd")

# Must match aiwit-viewer/data/LiveSession.kt.
SYNC_XOR_KEY = "jq_Q#`@Ui{&Nx:1HVMrvw$zKT[GX<9Wg".encode("ascii")
SYNC_SIGN_SALT = "eead%Hb27Zf$v#vG"
SYNC_APP_SN = "APK_local"


@dataclass(eq=False)
class Client:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    role: str = "unknown"          # app | camera
    channel: str = "cmd"           # cmd (8891/TLS) | keepalive (9307/plain)
    local_port: int = 0
    udid: str = ""
    sn: str = ""
    peer: str = ""
    connected_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def address(self) -> str:
        try:
            host, port = self.writer.get_extra_info("peername")[:2]
            return f"{host}:{port}"
        except Exception:
            return "?"


class _UdpKeepaliveProtocol(asyncio.DatagramProtocol):
    def __init__(self, server: "CmdServer") -> None:
        self.server = server

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.server.udp_transport = transport  # type: ignore[assignment]
        log.info("cmd UDP keepalive listening on 0.0.0.0:%s",
                 settings.camera_cmd_port)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.server._handle_udp_keepalive(data, addr)

    def error_received(self, exc: Exception) -> None:
        log.warning("cmd UDP keepalive error: %s", exc)


class CmdServer:
    def __init__(self, relay: Any) -> None:
        self.relay = relay
        self.clients: set[Client] = set()
        self.servers: list[asyncio.AbstractServer] = []
        self.ssl_context = self._make_ssl_context()
        self.udp_transport: asyncio.DatagramTransport | None = None
        # uid -> {addr, rand, last_seen}
        self.udp_cameras: dict[str, dict[str, Any]] = {}
        # peer -> relay tuple (pk/ip/video_port/speak_port) shared by every
        # viewer client for that camera.
        self.sessions: dict[str, dict[str, Any]] = {}
        # peer -> periodic preview/keepalive task for the camera cmd channel.
        self.preview_tasks: dict[str, asyncio.Task[None]] = {}
        # peer -> delayed relay release (the viewer briefly sends
        # preview-finish + wakeup when switching cameras).
        self.release_tasks: dict[str, asyncio.Task[None]] = {}
        # peer -> wakeup/preview payload waiting for the camera to connect to
        # the TLS command channel after a 9307 wake.
        self.pending_preview: dict[str, dict[str, Any]] = {}
        # The viewer's persistent app SN.  Used to sign the synthetic relay
        # sync packet so it matches what the phone would send.
        self.app_sn = self._load_app_sn()

    @staticmethod
    def _load_app_sn() -> str:
        try:
            value = (settings.data_dir / "app_sn.txt").read_text().strip()
            if value.startswith("APK_"):
                return value
        except OSError:
            pass
        return ""

    def _remember_app_sn(self, value: str) -> None:
        value = value.strip()
        if not value.startswith("APK_") or value == self.app_sn:
            return
        self.app_sn = value
        try:
            (settings.data_dir / "app_sn.txt").write_text(value + "\n")
        except OSError:
            pass

    def _make_ssl_context(self) -> ssl.SSLContext | None:
        if not settings.tls_cert.is_file() or not settings.tls_key.is_file():
            log.warning(
                "TLS cert/key missing (%s, %s); command server will listen "
                "without TLS",
                settings.tls_cert,
                settings.tls_key,
            )
            return None
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(settings.tls_cert), str(settings.tls_key))
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context

    async def start(self) -> None:
        listeners: list[tuple[int, ssl.SSLContext | None]] = [
            (settings.cmd_port, self.ssl_context)
        ]
        if settings.camera_cmd_port != settings.cmd_port:
            # Firmware flag 1 means plain TCP, not TLS.  Wrapping this port in
            # TLS leaves the camera stuck after the TCP connect.
            listeners.append((settings.camera_cmd_port, None))
        for port, ssl_context in listeners:
            server = await asyncio.start_server(
                lambda r, w, p=port: self._handle(r, w, p),
                "0.0.0.0",
                port,
                ssl=ssl_context,
            )
            self.servers.append(server)
            log.info("cmd server listening on 0.0.0.0:%s (tls=%s)", port,
                     bool(ssl_context))

        # The firmware can also use its UDP heartbeat path.  That path sends
        # plain JSON (unlike the binary/encrypted TCP keepalive), so it is the
        # preferred wake channel for this local backend.
        loop = asyncio.get_running_loop()
        await loop.create_datagram_endpoint(
            lambda: _UdpKeepaliveProtocol(self),
            local_addr=("0.0.0.0", settings.camera_cmd_port),
        )

    async def stop(self) -> None:
        for server in self.servers:
            server.close()
            await server.wait_closed()
        if self.udp_transport is not None:
            self.udp_transport.close()
            self.udp_transport = None
        for task in list(self.preview_tasks.values()):
            task.cancel()
        self.preview_tasks.clear()
        for task in list(self.release_tasks.values()):
            task.cancel()
        self.release_tasks.clear()
        for client in list(self.clients):
            try:
                client.writer.close()
                await client.writer.wait_closed()
            except Exception:
                pass
        self.clients.clear()

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter,
                      local_port: int = 0) -> None:
        tls = writer.get_extra_info("ssl_object") is not None
        channel = "cmd"
        if local_port == settings.camera_cmd_port and not tls:
            channel = "keepalive"
        client = Client(
            reader=reader,
            writer=writer,
            channel=channel,
            local_port=local_port,
        )
        self.clients.add(client)
        log.info("cmd client connected: %s channel=%s tls=%s",
                 client.address, channel, tls)
        buffer = ""
        decoder = json.JSONDecoder()
        try:
            while True:
                chunk = await reader.read(8192)
                if not chunk:
                    break
                if client.channel == "keepalive":
                    log.info("keepalive RX raw %s: %r", client.address, chunk[:240])
                buffer += chunk.decode("utf-8", "replace")
                while buffer:
                    # Strip whitespace and NULs between objects.
                    buffer = buffer.lstrip("\x00 \r\n\t")
                    if not buffer:
                        break
                    try:
                        obj, end = decoder.raw_decode(buffer)
                    except json.JSONDecodeError:
                        if len(buffer) > 1_000_000:
                            log.warning("cmd buffer overflow from %s", client.address)
                            buffer = ""
                        break
                    buffer = buffer[end:]
                    if isinstance(obj, dict):
                        await self._dispatch(client, obj)
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as exc:  # noqa: BLE001 - one bad client must not kill server
            log.exception("cmd client error: %s", exc)
        finally:
            log.info("cmd client disconnected: %s", client.address)
            self.clients.discard(client)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _send(self, client: Client, payload: dict[str, Any]) -> None:
        try:
            # ciapp's TLS cmd parser is line-oriented; without the trailing
            # newline it buffers our 131090/131087 commands forever and the
            # camera never logs cmd_server_msg_proc[...].
            raw = json.dumps(payload, separators=(",", ":")).encode() + b"\n"
            client.writer.write(raw)
            await client.writer.drain()
            log.debug("TX %s: %s", client.address, payload)
        except Exception as exc:
            log.warning("TX to %s failed: %s", client.address, exc)

    async def _send_raw(self, client: Client, payload: str) -> None:
        """Send an exact wire string (the standby protocol uses memcmp)."""
        try:
            client.writer.write(payload.encode())
            await client.writer.drain()
            log.info("TX raw %s [%s]: %r", client.address, client.channel,
                     payload.rstrip("\n"))
        except Exception as exc:
            log.warning("TX raw to %s failed: %s", client.address, exc)

    def _camera_for(self, peer: str) -> Client | None:
        """Return the awake camera command client (8891), not 9307 standby."""
        fallback = None
        for client in self.clients:
            if client.role != "camera":
                continue
            if peer and peer in (client.sn, client.udid):
                if client.channel == "cmd":
                    return client
                fallback = client
        return fallback

    def _keepalive_for(self, peer: str) -> Client | None:
        for client in self.clients:
            if client.role != "camera" or client.channel != "keepalive":
                continue
            if peer and peer in (client.sn, client.udid):
                return client
        return None

    async def _dispatch(self, client: Client, msg: dict[str, Any]) -> None:
        cmd = str(msg.get("cmd", ""))
        what = msg.get("what")
        if not cmd and what is None:
            return
        log.info("RX %s [%s/%s]: %s", client.address, client.role,
                 client.channel, msg)

        if what is not None:
            await self._handle_what(client, msg)
            return

        if cmd == "app-login":
            client.role = "app"
            client.udid = str(msg.get("udid", ""))
            self._remember_app_sn(client.udid)
            await self._send(client, {
                "cmd": "app-login",
                "err_no": 0,
                "ip": settings.public_ip,
                "udid": client.udid,
            })
            await self._send_devices_state(client)
            return

        if cmd in ("device-login", "device-heartbeat", "device-state",
                   "led-info", "device-online", "device-register"):
            client.role = "camera"
            if client.channel == "keepalive":
                client.channel = "cmd"
                log.info("camera %s: plain 9307 connection promoted to command channel",
                         client.address)
            udid = str(msg.get("udid") or msg.get("sn") or client.udid)
            if udid:
                client.udid = udid
            if msg.get("sn"):
                client.sn = str(msg["sn"])
            if not client.sn:
                client.sn = client.udid
            self._touch_device(client.udid or client.sn, msg)
            await self._send(client, {
                "cmd": cmd,
                "err_no": 0,
                "udid": client.udid,
                "state": 1,
            })
            return

        if cmd == "heartbeat":
            udid = str(msg.get("udid", ""))
            if udid.startswith("APK_"):
                self._remember_app_sn(udid)
            await self._send(client, {"cmd": "heartbeat", "err_no": 0,
                                     "sn": msg.get("sn", 0)})
            return

        if cmd == "wakeup":
            await self._handle_wakeup(client, msg)
            return

        if cmd == "preview-start":
            await self._handle_preview_start(client, msg)
            return

        if cmd == "preview-finish":
            peer = str(msg.get("peer", ""))
            # Do not tear down immediately: the viewer often sends
            # preview-finish then wakeup/preview-start for another camera
            # within a second, and closing the UDP relay breaks the session.
            self._schedule_release(peer)
            await self._send(client, {"cmd": "preview-finish", "err_no": 0,
                                     "peer": peer})
            return

        if cmd == "ping":
            await self._send(client, {"cmd": "ping", "err_no": 0,
                                     "peer": msg.get("peer", "")})
            return

        if cmd == "devices-state":
            await self._send_devices_state(client)
            return

        if cmd in ("stream-start", "stream-stop"):
            peer = str(msg.get("peer", ""))
            camera = self._camera_for(peer)
            if camera:
                await self._send(camera, msg)
            await self._send(client, {"cmd": cmd, "err_no": 0, "peer": peer})
            return

        # Keep the connection usable for vendor commands we do not model.
        await self._send(client, {"cmd": cmd, "err_no": 0})

    def _handle_udp_keepalive(self, data: bytes,
                              addr: tuple[str, int]) -> None:
        text = data.decode("utf-8", "replace").strip()
        log.info("UDP keepalive RX %s: %s", addr, text[:300])
        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            return
        if not isinstance(msg, dict):
            return
        uid = str(msg.get("uid") or msg.get("udid") or msg.get("sn") or "")
        if not uid:
            return
        rand = msg.get("rand")
        cam = self.udp_cameras.get(uid)
        if cam is None:
            cam = {"addrs": [], "rand": rand, "last_seen": None}
            self.udp_cameras[uid] = cam
        # The firmware runs several standby keepalive sockets with the same
        # uid/rand.  Wake all of them; the main one may not be the last packet.
        addrs = cam.setdefault("addrs", [])
        if addr not in addrs:
            addrs.append(addr)
        cam["addr"] = addr
        cam["rand"] = rand
        cam["last_seen"] = datetime.now(timezone.utc)
        self._touch_device(uid, msg)
        # The app may have asked for preview before the camera entered its
        # short standby window.  Answer the keepalive immediately with the
        # wake datagram instead of waiting for another app wakeup.
        if uid in self.pending_preview:
            self._wake_udp(uid)

    def _udp_camera_for(self, peer: str) -> dict[str, Any] | None:
        cam = self.udp_cameras.get(peer)
        if cam is None:
            return None
        last = cam.get("last_seen")
        if isinstance(last, datetime):
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - last).total_seconds() > 120:
                return None
        return cam

    def _wake_udp(self, peer: str) -> bool:
        cam = self._udp_camera_for(peer)
        if cam is None or self.udp_transport is None:
            return False
        rand = cam.get("rand")
        try:
            rand = int(rand)
        except (TypeError, ValueError):
            rand = 0
        # Exact format built by cmd_server_keepalive_udp.  The camera compares
        # the datagram with memcmp(), so spacing and field order matter.
        payload = json.dumps(
            {"what": 132000, "uid": peer, "rand": rand},
            separators=(",", ":"),
        )
        addrs = cam.get("addrs") or [cam.get("addr")]
        sent = 0
        for addr in addrs:
            if not addr:
                continue
            # Send twice: one socket may already be in its 1 s recv window;
            # the duplicate covers the next select iteration.
            self.udp_transport.sendto(payload.encode(), addr)
            self.udp_transport.sendto(payload.encode(), addr)
            sent += 1
        log.info("UDP wake sent to %s at %s: %s", peer, addrs, payload)
        return sent > 0

    async def _handle_what(self, client: Client, msg: dict[str, Any]) -> None:
        """Camera-side protocol (JSON objects keyed by `what`)."""
        try:
            what = int(msg.get("what"))
        except (TypeError, ValueError):
            return

        uid = str(msg.get("uid") or msg.get("udid") or msg.get("sn") or "")
        if uid:
            client.udid = uid
            if not client.sn:
                client.sn = uid
        peer = client.udid or client.sn

        if client.channel == "keepalive":
            client.role = "camera"
            if uid:
                self._touch_device(uid, msg)
            if what == 131081:  # standby registration
                log.info("camera %s entered standby keepalive", uid or "?")
                return
            if what == 131088:  # 1 s keepalive; answer exactly 16 bytes
                if peer and peer in self.pending_preview:
                    await self._send_raw(client, '{"what":132000}\n')
                    log.info("sent wake to standby camera %s", peer)
                else:
                    await self._send_raw(client, '{"what":131088}\n')
                return
            if what == 132000:
                log.info("standby camera %s acknowledged wake", uid or "?")
                return
            return

        # 8891/TLS command channel: these are camera messages, not app cmds.
        client.role = "camera"
        if uid:
            self._touch_device(uid, msg)
        if what == 131073:  # device login / first message after connect
            log.info("camera command channel logged in: %s", peer or "?")
            if client.channel == "keepalive":
                client.channel = "cmd"
                log.info("camera %s: plain 9307 login promoted to command channel",
                         client.address)
            if client.channel == "cmd":
                had_pending = peer in self.pending_preview
                await self._deliver_pending_preview(client)
                # The app's LiveSession can keep running across a backend
                # restart while the backend has forgotten the relay session.
                # If any viewer is connected and no pending request existed,
                # create a fresh session and start preview automatically.
                if not had_pending:
                    # ciapp only starts RTP and uploads PIR .ts2 when it has a
                    # client session.  Open a short automatic session on every
                    # PIR connect, then release it so the battery camera can
                    # return to standby.
                    session = await self._ensure_session(peer)
                    await self._broadcast_preview(session)
                    await self._send_camera_preview(peer, session)
                    self._schedule_release(peer, delay=45.0)
                    log.info("camera %s: auto-started 45 s PIR client session",
                             peer)
        elif what == 131087:
            # Do NOT answer 131087 with another 131087: ciapp treats that as
            # a status request and immediately sends 131087 again, producing
            # an infinite command-channel flood.
            log.debug("camera status heartbeat: %s", msg)
        elif what == 131100:
            log.info("camera %s reported standby/shutdown", peer or "?")
            # 131100 is a shutdown notification, not a status request.  The
            # camera waits for this ack before finishing cmd_server_stop and
            # sending RECORD_FILEINFO/oss_sync_file_v6 with the clip pk.
            await self._send(client, {
                "what": 131100,
                "ret": 0,
                "uid": peer,
            })
        if client.channel == "cmd" and peer in self.pending_preview:
            await self._deliver_pending_preview(client)

    def _load_last_pk(self, peer: str) -> str:
        """Reuse the camera's last session key when possible.

        The camera starts encoding before/while applying a newly delivered
        `pk`, so the first RTP packets after a new preview-start can still be
        encrypted with the previous key.  Reusing the persisted key across
        backend/app restarts keeps the viewer aligned with the camera.
        """
        try:
            path = settings.data_dir / "last_pk.json"
            data = json.loads(path.read_text() or "{}")
            entry = data.get(peer) or {}
            pk = str(entry.get("pk", ""))
            ts = int(entry.get("ts", 0))
            if len(pk) == 8 and (time.time() - ts) < 6 * 3600:
                return pk
        except (OSError, ValueError, TypeError):
            pass
        return ""

    async def _ensure_session(self, peer: str) -> dict[str, Any]:
        self._cancel_release(peer)
        session = self.sessions.get(peer)
        if session is not None:
            return session
        video_port, speak_port = await self.relay.allocate(peer)
        session = {
            "peer": peer,
            "pk": self._load_last_pk(peer) or new_pk(),
            "ip": settings.public_ip,
            "video_port": video_port,
            "audio_port": video_port,
            "speak_port": speak_port,
        }
        self.sessions[peer] = session
        # Persist the last session key so clips uploaded without
        # oss_sync_file_v6 can still be decrypted by the gallery.
        try:
            path = settings.data_dir / "last_pk.json"
            data: dict[str, Any] = {}
            if path.is_file():
                data = json.loads(path.read_text() or "{}")
            data[peer] = {
                "pk": session["pk"],
                "ts": int(datetime.now(timezone.utc).timestamp()),
            }
            path.write_text(json.dumps(data))
        except (OSError, ValueError, TypeError):
            pass
        log.info("relay session %s: pk=%s video=%s speak=%s",
                 peer, session["pk"], video_port, speak_port)
        return session

    async def _broadcast_preview(self, session: dict[str, Any]) -> None:
        base = {"err_no": 0, **session}
        for client in list(self.clients):
            if client.role != "app":
                continue
            await self._send(client, {
                "cmd": "preview-start",
                "msg_type": "notification",
                "state": 1,
                **base,
            })
            await self._send(client, {
                "cmd": "fast-streaming",
                "msg_type": "notification",
                "state": 1,
                **base,
            })

    def _camera_start_payload(self, peer: str,
                              session: dict[str, Any]) -> dict[str, Any]:
        """Vendor `131091`: same relay tuple as 131090, different `what`.

        The camera's 131091 handler tail enables the relay and invokes the
        common-stream start path; 131090 alone only programs existing senders.
        """
        payload = self._camera_preview_payload(peer, session)
        payload["what"] = 131091
        return payload

    def _camera_preview_payload(self, peer: str,
                                session: dict[str, Any]) -> dict[str, Any]:
        """Camera-side preview command.

        The firmware variants use different names for the same relay tuple
        (`ip`/`video_port` vs `relay_ip`/`relay_port`), so include aliases.

        A non-empty `peer` is required: ciapp's 131090 handler branches at
        `0x5b180`, calls `rtp_send_relay_enable_set(1)` and starts the KCP
        `relay_video` path.  Without it the camera keeps the plain relay
        disabled and never sends KCP/RTP to us.  This is the Path B trigger.
        """
        ip = session.get("ip", settings.public_ip)
        video = session.get("video_port", settings.udp_base)
        speak = session.get("speak_port", settings.udp_base + 1)
        now = datetime.now()
        now_text = now.strftime("%Y-%m-%d %H:%M:%S")
        return {
            # ciapp calls common_set_datetime() from this field.  Without it
            # the camera boots at 1970-01-01 and new clips are stored under
            # /19700101/..., which the app's date-based list does not show.
            "time": now_text,
            "datetime": now_text,
            "date": now_text,
            "current_time": int(now.timestamp()),
            "what": 131090,
            "uid": peer,
            # Non-empty peer selects ciapp's relay/KCP branch (0x5b180),
            # which calls rtp_send_relay_enable_set(1).  The vendor cloud
            # puts the viewer's app SN here; uid stays the camera SN.
            "peer": self.app_sn or "APP",
            "pk": session.get("pk", ""),
            "ip": ip,
            "video_ip": ip,
            "relay_ip": ip,
            "video_port": video,
            "audio_port": session.get("audio_port", video),
            "speak_port": speak,
            "port": video,
            "relay_port": video,
            "relay_speak_port": speak,
            "state": 2,
            "mode": 3,
            "token": "live",
            "category": "unknow",
            "no_reply": 1,
            "type": 0,
            "relay_type": 0,
            "stream_type": 0,
            "kcp": 1,
            "p2p": 1,
        }

    def _build_sync_packet(self, peer: str) -> bytes:
        """Build the viewer `cmd:sync` NAT-punch packet.

        Mirrors aiwit-viewer LiveSession.buildSyncPacket():
          0x90 + 11 zero bytes + XOR(json, SYNC_XOR_KEY)
        The camera treats a received sync as an active relay client, which is
        what makes it start RTP output and .ts2 uploads.
        """
        k = "0" + hashlib.md5(
            (SYNC_SIGN_SALT + (self.app_sn or SYNC_APP_SN) + "sync")
            .encode("utf-8")
        ).hexdigest()
        payload = json.dumps({
            "cmd": "sync",
            "udid": self.app_sn or SYNC_APP_SN,
            "peer": peer,
            "type": "udp",
            "k": k,
            "from": 1,
        }, separators=(",", ":")).encode("utf-8")
        body = bytes(
            b ^ SYNC_XOR_KEY[i % len(SYNC_XOR_KEY)]
            for i, b in enumerate(payload)
        )
        return b"\x90" + b"\x00" * 11 + body

    async def _preview_loop(self, peer: str,
                            session: dict[str, Any]) -> None:
        """Keep the camera and its relay client session alive.

        ciapp's cmd_server_check_standby() puts the camera back to sleep after
        ~25 s without a command.  Additionally, the camera only starts RTP /
        .ts2 upload when it sees a relay client `cmd:sync` on its video port.
        The app sends those from the phone; the backend sends a synthetic one
        so PIR-only recordings upload even without the app open.
        """
        tick = 0
        try:
            while peer in self.sessions:
                # Viewer NAT punch every 2 s, like the app's LiveSession.
                self.relay.send_to_camera(peer, self._build_sync_packet(peer))
                # Path B: tell ciapp a viewer is present and relay/KCP mode
                # is enabled.  The camera's thread_rtp_recv_main consumes
                # clients_cnt/relay_enable/video_recv_rate and calls
                # rtp_send_relay_enable_set(1).
                self.relay.send_relay_control(peer)
                if tick % 4 == 0:
                    camera = self._camera_for(peer)
                    if camera is not None and camera.channel == "cmd":
                        await self._send(
                            camera,
                            self._camera_preview_payload(peer, session),
                        )
                tick += 1
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            pass

    def _stop_preview(self, peer: str) -> None:
        task = self.preview_tasks.pop(peer, None)
        if task is not None:
            task.cancel()

    def _cancel_release(self, peer: str) -> None:
        task = self.release_tasks.pop(peer, None)
        if task is not None:
            task.cancel()

    def _schedule_release(self, peer: str, delay: float = 120.0) -> None:
        # Keep the 131090 keepalive loop running while the delayed release is
        # pending.  The viewer sends preview-finish during normal UI churn;
        # cancelling the loop immediately makes the camera stop RTP after ~20 s.
        self._cancel_release(peer)

        async def delayed() -> None:
            try:
                # A PIR/cold boot can take 10-30 s before the camera reaches
                # 8891.  Keep the relay tuple alive long enough for the camera
                # to receive the pk/ports when it connects.
                await asyncio.sleep(delay)
                if peer in self.sessions:
                    self.sessions.pop(peer, None)
                    self.pending_preview.pop(peer, None)
                    self.relay.release(peer)
                    log.info("relay session %s released after preview-finish",
                             peer)
            except asyncio.CancelledError:
                pass

        self.release_tasks[peer] = asyncio.create_task(delayed())

    async def _send_camera_preview(self, peer: str,
                                   session: dict[str, Any]) -> None:
        camera = self._camera_for(peer)
        if camera is not None and camera.channel == "cmd":
            await self._send(camera,
                             self._camera_preview_payload(peer, session))
            # Vendor sequence: 131090 (configure relay tuple) -> 131091
            # (start audio/relay, same full tuple) -> 131093 -> 131090 again
            # so the senders created by 131091 get their destination.
            await self._send(camera, self._camera_start_payload(peer, session))
            await self._send(camera, {
                "what": 131093,
                "uid": peer,
                "pk": session.get("pk", ""),
                "ret": 0,
            })
            await asyncio.sleep(0.1)
            await self._send(camera,
                             self._camera_preview_payload(peer, session))
            log.info("camera %s: sent preview-start (what=131090) + 131093 %s",
                     peer, session)
            task = self.preview_tasks.get(peer)
            if task is None or task.done():
                self.preview_tasks[peer] = asyncio.create_task(
                    self._preview_loop(peer, session)
                )
        else:
            self.pending_preview[peer] = dict(session)

    async def _deliver_pending_preview(self, client: Client) -> None:
        peer = client.udid or client.sn
        if not peer:
            return
        payload = self.pending_preview.pop(peer, None)
        if payload is None:
            return
        # The camera parses this as its own `what` command.  The vendor cloud
        # sends the same relay parameters that the app receives in `wakeup`.
        request = self._camera_preview_payload(peer, payload)
        await self._send(client, request)
        await self._send(client, self._camera_start_payload(peer, payload))
        await self._send(client, {
            "what": 131093,
            "uid": peer,
            "pk": payload.get("pk", ""),
            "ret": 0,
        })
        await asyncio.sleep(0.1)
        await self._send(client, request)
        log.info("camera %s: sent preview-start (what=131090/131093) %s",
                 peer, request)

    def _touch_device(self, sn_or_udid: str, msg: dict[str, Any]) -> None:
        if not sn_or_udid:
            return
        # Test/app identifiers are not cameras.  They used to create phantom
        # rows in `device`, which the app listed as extra "Camera" entries.
        if sn_or_udid.upper() == "TEST" or sn_or_udid.upper().startswith("APK_"):
            return
        with db_session() as db:
            device = get_device_by_udid(db, sn_or_udid) or get_device_by_sn(db, sn_or_udid)
            if device is None:
                user = get_or_seed_user(db)
                device = ensure_device(
                    db,
                    user_id=user.id or 0,
                    sn=sn_or_udid,
                    udid=sn_or_udid,
                    name=str(msg.get("name") or "Camera"),
                )
            device.state = 1
            device.last_seen = datetime.now(timezone.utc)
            battery = msg.get("battery") or msg.get("battery_level")
            if isinstance(battery, (int, float)):
                device.battery_level = int(battery)
            db.add(device)
            db.commit()

    async def _send_devices_state(self, client: Client) -> None:
        with db_session() as db:
            devices = db.exec(select(Device)).all()
            payload = [device_to_dict(d) for d in devices]
        await self._send(client, {
            "cmd": "devices-state",
            "err_no": 0,
            "devices": payload,
        })

    async def _handle_preview_start(self, client: Client,
                                    msg: dict[str, Any]) -> None:
        peer = str(msg.get("peer") or msg.get("device_sn") or msg.get("sn") or "")
        if not peer:
            await self._send(client, {"cmd": "preview-start", "err_no": 2,
                                     "msg": "missing peer"})
            return
        session = await self._ensure_session(peer)
        base = {"err_no": 0, **session}
        await self._broadcast_preview(session)
        # The app treats this as an unsolicited notification, so send the
        # notification form (not just an ack) with the shared pk/relay tuple.
        await self._send(client, {
            "cmd": "preview-start",
            "msg_type": "notification",
            "state": 1,
            **base,
        })
        await self._send(client, {
            "cmd": "fast-streaming",
            "msg_type": "notification",
            "state": 1,
            **base,
        })
        await self._send_camera_preview(peer, session)

    async def _handle_wakeup(self, client: Client, msg: dict[str, Any]) -> None:
        peer = str(msg.get("peer") or msg.get("device_sn") or msg.get("sn") or "")
        if not peer:
            await self._send(client, {"cmd": "wakeup", "err_no": 2,
                                     "msg": "missing peer"})
            return

        with db_session() as db:
            device = get_device_by_sn(db, peer) or get_device_by_udid(db, peer)
            if device is None:
                user = get_or_seed_user(db)
                device = ensure_device(
                    db, user_id=user.id or 0, sn=peer, udid=peer, name="Camera"
                )
            device.state = 1
            device.last_seen = datetime.now(timezone.utc)
            db.add(device)
            db.commit()
            device_payload = device_to_dict(device)

        session = await self._ensure_session(peer)
        base = {"err_no": 0, **session}
        # The app's LiveSession reads these from the wakeup reply.
        await self._send(client, {"cmd": "wakeup", **base})
        await self._send(client, {
            "cmd": "preview-start",
            "msg_type": "notification",
            "state": 1,
            **base,
        })
        await self._send(client, {
            "cmd": "fast-streaming",
            "msg_type": "notification",
            "state": 1,
            **base,
        })

        # `base` is the app-facing wakeup payload.  The camera needs the same
        # relay tuple in its own `what` command.  Store it until the camera is
        # reachable (either already on 8891 or after a 9307 wake).
        self.pending_preview[peer] = {
            key: value for key, value in base.items() if key != "err_no"
        }
        camera = self._camera_for(peer)
        keepalive = self._keepalive_for(peer)
        if self._wake_udp(peer):
            log.info("wakeup for %s: sent UDP wake", peer)
        elif camera is not None and camera.channel == "cmd":
            await self._deliver_pending_preview(camera)
        elif keepalive is not None:
            await self._send_raw(keepalive, '{"what":132000}\n')
            log.info("wakeup for %s: sent 132000 to standby camera", peer)
        else:
            log.info("wakeup for %s: no camera connection yet (pending)", peer)

        log.info("live session %s: pk=%s video=%s speak=%s",
                 peer, session["pk"], session["video_port"],
                 session["speak_port"])
