"""Tiny UDP relay for the camera's cloud video path.

In the vendor architecture the camera sends RTP/KCP datagrams to a cloud
relay address and the client sends sync/control packets to the same address.
The relay forwards datagrams between the two peers.

Path B specifics (from the extracted ciapp binary):

* `thread_rtp_recv_main` listens on the camera's UDP socket and accepts plain
  JSON relay-control messages.  `check_app_client_count` reads
  `clients_cnt`, `relay_enable` and `video_recv_rate`; `relay_enable=1`
  calls `rtp_send_relay_enable_set(1)`.
* When relay mode is enabled the camera wraps RTP in KCP (`relay_video`).
  The relay must ACK each KCP PUSH segment and forward its payload to the
  viewer as a plain RTP datagram.
"""

from __future__ import annotations

import asyncio
import json
import logging
import struct
import time
from dataclasses import dataclass, field
from typing import Any

from .config import settings

log = logging.getLogger("aiwit.relay")

# Same XOR key as the viewer's LiveSession.kt.
SYNC_XOR_KEY = "jq_Q#`@Ui{&Nx:1HVMrvw$zKT[GX<9Wg".encode("ascii")

# KCP command constants (skywind3000/kcp).
IKCP_CMD_PUSH = 81
IKCP_CMD_ACK = 82
IKCP_CMD_WASK = 83
IKCP_CMD_WINS = 84
KCP_HEADER = struct.Struct("<IBBHIIII")
KCP_HEADER_SIZE = KCP_HEADER.size
KCP_WINDOW = 512

# ciapp's VCTP2PFec wrapper: 20-byte header, then the KCP segment.
FEC_MAGIC = b"\xff\x73\x15\xff"
FEC_HEADER_SIZE = 20


def _xor_decode(data: bytes) -> bytes:
    return bytes(
        b ^ SYNC_XOR_KEY[i % len(SYNC_XOR_KEY)]
        for i, b in enumerate(data)
    )


def relay_control_json(clients: int = 1) -> bytes:
    """Message consumed by ciapp's `check_app_client_count`.

    `relay_enable` is the flag that actually switches the camera's RTP sender
    from the disabled/plain path to the KCP `relay_video` path.
    """
    return json.dumps(
        {
            "clients_cnt": clients,
            "relay_enable": 1,
            "video_recv_rate": 1000.0,
        },
        separators=(",", ":"),
    ).encode("utf-8")


@dataclass
class KcpState:
    """Minimal receive-side KCP state for one camera endpoint."""

    conv: int = 0
    next_sn: int = 0
    packets: int = 0
    forwarded: int = 0
    logged: bool = False


class RelayProtocol(asyncio.DatagramProtocol):
    def __init__(self, port: int) -> None:
        self.port = port
        self.transport: asyncio.DatagramTransport | None = None
        self.peers: set[tuple[str, int]] = set()
        # Camera's observed source address.  ciapp binds an ephemeral port,
        # not `video_port`; replies must go to the address it sent from.
        self.camera_addr: tuple[str, int] | None = None
        self.kcp: dict[tuple[str, int], KcpState] = {}
        self.last_control = 0.0
        self.sync_logged: set[tuple[str, int]] = set()
        self.viewer_logged: set[tuple[str, int]] = set()
        self.fec_logged: set[tuple[str, int]] = set()
        self.fec_forward_logged: set[tuple[str, int]] = set()
        self.sync_raw_logged: set[tuple[str, int]] = set()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]
        log.info("udp relay listening on :%s", self.port)

    # -- camera relay control -------------------------------------------------
    def _send_relay_control(self, addr: tuple[str, int]) -> None:
        """Tell ciapp that a viewer is present and relay/KCP mode is enabled."""
        if self.transport is None:
            return
        now = time.monotonic()
        if now - self.last_control < 0.5:
            return
        self.last_control = now
        try:
            self.transport.sendto(relay_control_json(1), addr)
        except OSError:
            pass

    @staticmethod
    def _looks_like_kcp(data: bytes) -> bool:
        """Rootless podman rewrites the camera source IP to 10.89.6.x.

        Identify camera KCP by the standard header shape, not by the observed
        source address.
        """
        if len(data) < KCP_HEADER_SIZE or data[4] not in (
            IKCP_CMD_PUSH, IKCP_CMD_ACK, IKCP_CMD_WASK, IKCP_CMD_WINS,
        ):
            return False
        try:
            length = KCP_HEADER.unpack_from(data)[7]
        except struct.error:
            return False
        return length <= len(data) - KCP_HEADER_SIZE

    def _handle_camera_sync(self, data: bytes, addr: tuple[str, int]) -> None:
        """Decode the camera's 0x90-wrapped cmd:sync and answer it."""
        try:
            msg = json.loads(_xor_decode(data[12:]).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if msg.get("cmd") != "sync":
            return
        if int(msg.get("from", 0)) == 1:
            if addr not in self.viewer_logged:
                self.viewer_logged.add(addr)
                log.info("viewer sync from %s", addr)
            return
        if not (int(msg.get("from", 0)) == 3 or msg.get("peer") == "APP"):
            return
        if addr not in self.sync_logged:
            self.sync_logged.add(addr)
            log.info("camera relay sync from %s (%s); enabling relay/KCP",
                     addr, msg.get("udid", "?"))
        self._send_relay_control(addr)

    # -- KCP receive side -----------------------------------------------------
    def _send_ack(self, addr: tuple[str, int], conv: int, sn: int,
                  una: int) -> None:
        if self.transport is None:
            return
        ts = int(time.time() * 1000) & 0xFFFFFFFF
        ack = KCP_HEADER.pack(conv, IKCP_CMD_ACK, 0, KCP_WINDOW, ts,
                              sn, una, 0)
        try:
            self.transport.sendto(ack, addr)
        except OSError:
            pass

    def _handle_fec(self, data: bytes,
                    addr: tuple[str, int]) -> None:
        """Unwrap ciapp's VCTP2PFec packet and process the inner packet.

        FEC header (little-endian):
          0  magic 0xff1573ff
          4  group/sequence (high16 = group ID)
          8  flags
          10 i (packet index), 11 n (group size), 12 k (data count)
          13 app_type
          16 timestamp
          20 payload (KCP segment or RTP packet)
        """
        if len(data) <= FEC_HEADER_SIZE:
            return
        i = data[10]
        k = data[12]
        payload = data[FEC_HEADER_SIZE:]
        if addr not in self.fec_logged:
            self.fec_logged.add(addr)
            log.info("FEC from camera %s header=%s i=%s n=%s k=%s payload=%s",
                     addr, data[:FEC_HEADER_SIZE].hex(), i, data[11], k,
                     payload[:24].hex())
        # Parity packets are not needed for a lossless LAN stream.
        if i >= k:
            return
        inner = None
        if self._looks_like_kcp(payload):
            inner = self._handle_kcp(payload, addr)
        elif payload[:1] and payload[0] in (0x80, 0x81, 0x82, 0x83):
            inner = payload
        if inner:
            if addr not in self.fec_forward_logged:
                self.fec_forward_logged.add(addr)
                log.info("FEC forward peers=%s payload_first=%s",
                         list(self.peers), inner[:8].hex())
            for peer in list(self.peers):
                if peer == addr:
                    continue
                try:
                    self.transport.sendto(inner, peer)  # type: ignore[union-attr]
                except OSError:
                    self.peers.discard(peer)

    def _handle_kcp(self, data: bytes, addr: tuple[str, int]) -> bytes | None:
        """ACK a KCP segment and return its payload for the viewer."""
        if len(data) < KCP_HEADER_SIZE:
            return None
        try:
            conv, cmd, frg, wnd, ts, sn, una, length = KCP_HEADER.unpack_from(data)
        except struct.error:
            return None
        if length > len(data) - KCP_HEADER_SIZE:
            return None
        payload = data[KCP_HEADER_SIZE:KCP_HEADER_SIZE + length]
        state = self.kcp.setdefault(addr, KcpState(conv=conv))
        state.conv = conv
        state.packets += 1

        if cmd == IKCP_CMD_PUSH:
            # ACK immediately; the camera's send queue blocks when no ACKs
            # arrive.  `una=sn+1` frees this segment on the sender.
            self._send_ack(addr, conv, sn, sn + 1)
            if not state.logged:
                state.logged = True
                log.info("KCP from camera %s conv=%s first sn=%s len=%s",
                         addr, conv, sn, length)
            if payload:
                state.forwarded += 1
                return payload
        elif cmd == IKCP_CMD_WASK:
            # Window probe: answer with WINS.
            if self.transport is not None:
                ts2 = int(time.time() * 1000) & 0xFFFFFFFF
                wins = KCP_HEADER.pack(conv, IKCP_CMD_WINS, 0, KCP_WINDOW,
                                       ts2, sn, una, 0)
                try:
                    self.transport.sendto(wins, addr)
                except OSError:
                    pass
        elif cmd == IKCP_CMD_ACK:
            # We only send control JSON (not KCP data), so nothing to free.
            pass
        return None

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if not data:
            return
        is_fec = data[:4] == FEC_MAGIC
        is_kcp = self._looks_like_kcp(data)
        is_camera = bool(
            (settings.camera_ip and addr[0] == settings.camera_ip)
            or is_kcp or is_fec
        )
        if is_camera:
            self.camera_addr = addr
        if is_fec:
            return self._handle_fec(data, addr)
        if not (len(data) > 1 and data[0] == 0x90):
            if is_camera:
                payload = None
                if is_kcp:
                    payload = self._handle_kcp(data, addr)
                elif data[0] in (0x80, 0x81, 0x82, 0x83):
                    # Plain RTP fallback (relay mode disabled).
                    payload = data
                if payload:
                    # Camera -> viewer: KCP carries a complete RTP packet.
                    for peer in list(self.peers):
                        if peer == addr:
                            continue
                        try:
                            self.transport.sendto(payload, peer)  # type: ignore[union-attr]
                        except OSError:
                            self.peers.discard(peer)
                    return
            log.info("relay :%s RX %s len=%s first=%s",
                     self.port, addr, len(data), data[:8].hex())
        self.peers.add(addr)

        if data[:1] == b"\x90" and self.transport is not None:
            if addr not in self.sync_raw_logged:
                self.sync_raw_logged.add(addr)
                try:
                    body = _xor_decode(data[12:])[:160].decode("utf-8", "replace")
                except Exception:
                    body = "<decode failed>"
                log.info("0x90 sync from %s len=%s body=%s", addr, len(data), body)
            # The camera's sync is also NAT-rewritten to 10.89.6.x; identify
            # it from the decrypted JSON (`from:3` / `peer:APP`).
            self._handle_camera_sync(data, addr)
            try:
                self.transport.sendto(data, addr)
                # Also forward the punch to the camera's RTP socket.  ciapp
                # waits for the viewer's sync before it starts sending RTP
                # when it is behind the local relay.
                if settings.camera_ip:
                    self.transport.sendto(
                        data, (settings.camera_ip, self.port)
                    )
            except OSError:
                pass
            return
        for peer in list(self.peers):
            if peer == addr:
                continue
            try:
                self.transport.sendto(data, peer)  # type: ignore[union-attr]
            except OSError:
                self.peers.discard(peer)

    def error_received(self, exc: Exception) -> None:
        log.debug("udp relay :%s error: %s", self.port, exc)

    def connection_lost(self, exc: Exception | None) -> None:
        log.info("udp relay :%s closed", self.port)


@dataclass
class Session:
    peer: str
    video_port: int
    speak_port: int
    transports: list[asyncio.DatagramTransport] = field(default_factory=list)


class UdpRelay:
    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self.used: set[int] = set()
        self.loop: asyncio.AbstractEventLoop | None = None

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()

    async def stop(self) -> None:
        for session in list(self.sessions.values()):
            for transport in session.transports:
                transport.close()
        self.sessions.clear()
        self.used.clear()

    async def allocate(self, peer: str) -> tuple[int, int]:
        if peer in self.sessions:
            s = self.sessions[peer]
            return s.video_port, s.speak_port
        if self.loop is None:
            # Called before startup only in tests; allocate without sockets.
            return settings.udp_base, settings.udp_base + 1

        for base in range(settings.udp_base, settings.udp_base + settings.udp_count, 2):
            video, speak = base, base + 1
            if video in self.used or speak in self.used:
                continue
            try:
                vt, _ = await self._listen(video)
                st, _ = await self._listen(speak)
            except OSError:
                continue
            self.used.update((video, speak))
            session = Session(peer=peer, video_port=video, speak_port=speak,
                              transports=[vt, st])
            self.sessions[peer] = session
            log.info("live session %s -> udp video=%s speak=%s",
                     peer, video, speak)
            return video, speak

        # Range exhausted: reuse the first pair rather than fail the wakeup.
        return settings.udp_base, settings.udp_base + 1

    async def _listen(self, port: int) -> tuple[asyncio.DatagramTransport,
                                                asyncio.DatagramProtocol]:
        assert self.loop is not None
        return await self.loop.create_datagram_endpoint(
            lambda: RelayProtocol(port),
            local_addr=("0.0.0.0", port),
        )

    def send_to_camera(self, peer: str, data: bytes) -> None:
        """Send a viewer NAT-punch/control datagram to the camera."""
        session = self.sessions.get(peer)
        if session is None or not settings.camera_ip:
            return
        protocol = session.transports[0].get_protocol()
        target = getattr(protocol, "camera_addr", None)
        if target is None:
            target = (settings.camera_ip, session.video_port)
        try:
            session.transports[0].sendto(data, target)
        except OSError:
            pass

    def send_relay_control(self, peer: str) -> None:
        """Enable ciapp's relay/KCP sender for an active session."""
        session = self.sessions.get(peer)
        if session is None:
            return
        protocol = session.transports[0].get_protocol()
        target = getattr(protocol, "camera_addr", None)
        if target is None:
            target = (settings.camera_ip, session.video_port)
        try:
            session.transports[0].sendto(relay_control_json(1), target)
        except OSError:
            pass

    def release(self, peer: str) -> None:
        session = self.sessions.pop(peer, None)
        if session is None:
            return
        self.used.discard(session.video_port)
        self.used.discard(session.speak_port)
        for transport in session.transports:
            transport.close()
        log.info("live session %s released (udp %s/%s)",
                 peer, session.video_port, session.speak_port)
