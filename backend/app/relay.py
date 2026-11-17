"""Tiny UDP relay for the camera's cloud video path.

In the vendor architecture the camera sends RTP/sync datagrams to a cloud
relay address and the client sends sync packets to the same address. The relay
only needs to forward datagrams between the two peers; video payloads remain
AES-encrypted with the per-session `pk` from the command channel.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from .config import settings

log = logging.getLogger("aiwit.relay")


class RelayProtocol(asyncio.DatagramProtocol):
    def __init__(self, port: int) -> None:
        self.port = port
        self.transport: asyncio.DatagramTransport | None = None
        self.peers: set[tuple[str, int]] = set()
        # Camera's observed source address.  ciapp binds an ephemeral port,
        # not `video_port`; replies must go to the address it sent from.
        self.camera_addr: tuple[str, int] | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]
        log.info("udp relay listening on :%s", self.port)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if not data:
            return
        if settings.camera_ip and addr[0] == settings.camera_ip:
            self.camera_addr = addr
        if not (len(data) > 1 and data[0] == 0x90):
            log.info("relay :%s RX %s len=%s first=%s",
                     self.port, addr, len(data), data[:8].hex())
        self.peers.add(addr)
        # Echo sync/NAT-punch packets so the sender learns the mapped address.
        if data[:1] == b"\x90" and self.transport is not None:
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
        """Send a viewer NAT-punch datagram to the camera's RTP socket."""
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

    def release(self, peer: str) -> None:
        session = self.sessions.pop(peer, None)
        if session is None:
            return
        for transport in session.transports:
            transport.close()
            self.used.discard(session.video_port)
            self.used.discard(session.speak_port)
        log.info("live session %s released", peer)
