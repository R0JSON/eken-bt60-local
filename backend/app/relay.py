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
IKCP_CMD_NACK = 85
KCP_HEADER = struct.Struct("<IBBHIIII")
KCP_HEADER_SIZE = KCP_HEADER.size
KCP_WINDOW = 512
# How long to wait for a retransmitted segment before skipping the hole.
# KCP needs to see the gap closed by a retransmission; skipping early makes
# the sender believe the hole was received and triggers a resend storm.
KCP_GAP_TIMEOUT = 2.0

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
            "video_recv_rate": 0.0,
        },
        separators=(",", ":"),
    ).encode("utf-8")


@dataclass
class KcpState:
    """Receive-side KCP state for one camera endpoint.

    Delivery to the viewer must be in order: an HEVC access unit is spread
    over many RTP packets, and decoding it with a hole produces the gray
    concealment frame.  KCP itself is reliable, so the relay only advances
    `una` over contiguous segments and lets the camera retransmit the gaps.
    """

    conv: int = 0
    next_sn: int = 0
    packets: int = 0
    forwarded: int = 0
    logged: bool = False
    started: bool = False
    pending: dict[int, bytes] = field(default_factory=dict)
    gap_since: float = 0.0
    gap_skips: int = 0
    retransmits: int = 0
    last_nack: float = 0.0
    nacks: int = 0


class RelayProtocol(asyncio.DatagramProtocol):
    def __init__(self, port: int) -> None:
        self.port = port
        self.transport: asyncio.DatagramTransport | None = None
        self.peers: set[tuple[str, int]] = set()
        # Camera's observed source address.  ciapp binds an ephemeral port,
        # not `video_port`; replies must go to the address it sent from.
        self.camera_addr: tuple[str, int] | None = None
        # ciapp's relay-control socket (the source of its 0x90 cmd:sync).
        # This can differ from the KCP/RTP source port.
        self.camera_sync_addr: tuple[str, int] | None = None
        self.kcp: dict[tuple[str, int], KcpState] = {}
        self.last_control = 0.0
        self.sync_logged: set[tuple[str, int]] = set()
        self.viewer_logged: set[tuple[str, int]] = set()
        self.fec_logged: set[tuple[str, int]] = set()
        self.fec_forward_logged: set[tuple[str, int]] = set()
        self.sync_raw_logged: set[tuple[str, int]] = set()
        # Last RTP packets seen from the camera, replayed to a viewer that
        # sends its first sync just after the camera's initial FEC burst.
        self.rtp_cache: list[bytes] = []
        self.last_replay = 0.0
        self.cache_start = 0.0
        # Diagnostics: which camera sockets feed video, and the RTP identity
        # (sequence/SSRC) of each forwarded payload.
        self.rx_sources: dict[tuple[str, int], int] = {}
        self.samples: dict[tuple[str, int], int] = {}
        self.rx_total = 0
        # On the speak port: the video protocol whose camera_addr/camera_sync_addr
        # tells us where to deliver viewer talkback audio.
        self.audio_peer: RelayProtocol | None = None
        self.audio_forward_logged = False
        self.audio_packets = 0
        self.audio_sync_logged = False
        self.speaker_logged = False
        self.audio_wait_logged = False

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

    def _dump_rtp(self) -> None:
        """Persist the most recent camera RTP packets for offline analysis."""
        try:
            path = settings.data_dir / "rtp_dump.bin"
            with path.open("wb") as fh:
                for packet in self.rtp_cache[-256:]:
                    fh.write(struct.pack("<I", len(packet)))
                    fh.write(packet)
        except OSError:
            pass

    def _sample_payload(self, addr: tuple[str, int], tag: str,
                        payload: bytes) -> None:
        self.rx_sources[addr] = self.rx_sources.get(addr, 0) + 1
        self.rx_total += 1
        seen = self.samples.get(addr, 0)
        if seen < 4 and payload[:1] and payload[0] == 0x80:
            self.samples[addr] = seen + 1
            seq = int.from_bytes(payload[2:4], "big")
            ssrc = int.from_bytes(payload[8:12], "big")
            log.info("RX sample %s src=%s len=%s seq=%s ssrc=%08x type=%s",
                     tag, addr, len(payload), seq, ssrc, payload[1] & 0x7f)
        if self.rx_total % 1000 == 0:
            log.info("RX sources total=%s %s", self.rx_total, self.rx_sources)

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
            now = time.monotonic()
            if (self.rtp_cache and now - self.last_replay >= 0.5
                    and now - self.cache_start < 5.0):
                self.last_replay = now
                replay = self.rtp_cache[-96:]
                types = []
                for packet in replay:
                    if len(packet) > 1:
                        types.append(packet[1] & 0x7f)
                log.info("relay :%s replay %d fresh RTP to %s types=%s",
                         self.port, len(replay), addr, types[-8:])
                self._dump_rtp()
                for packet in replay:
                    try:
                        self.transport.sendto(packet, addr)  # type: ignore[union-attr]
                    except OSError:
                        break
            return
        if not (int(msg.get("from", 0)) == 3 or msg.get("peer") == "APP"):
            return
        self.camera_sync_addr = addr
        if addr not in self.sync_logged:
            self.sync_logged.add(addr)
            # New camera relay session: start a fresh cache so the viewer gets
            # this session's VPS/SPS/PPS + IDR, never packets from an old key.
            self.rtp_cache.clear()
            self.cache_start = time.monotonic()
            self.last_replay = 0.0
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

    def _send_nack(self, addr: tuple[str, int], conv: int,
                   una: int, max_sn: int) -> None:
        """Ask ciapp's nodelay KCP sender to retransmit `una`.

        The vendor's ikcp_input in nodelay mode ignores ACKs and handles
        cmd 85 (IKCP_CMD_NACK) by moving the segment with `sn == una` from
        its send queue back to the send buffer.
        """
        if self.transport is None:
            return
        ts = int(time.time() * 1000) & 0xFFFFFFFF
        ahead = max(0, max_sn - una) & 0xFFFFFFFF
        nack = KCP_HEADER.pack(conv, IKCP_CMD_NACK, 0, KCP_WINDOW, ts,
                               ahead, una, 0)
        try:
            self.transport.sendto(nack, addr)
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
        self._sample_payload(addr, "fec", payload)
        if addr not in self.fec_logged:
            self.fec_logged.add(addr)
            log.info("FEC from camera %s header=%s i=%s n=%s k=%s payload=%s",
                     addr, data[:FEC_HEADER_SIZE].hex(), i, data[11], k,
                     payload[:24].hex())
        # Parity packets are not needed for a lossless LAN stream.
        if i >= k:
            return
        inners: list[bytes] = []
        if self._looks_like_kcp(payload):
            inners = self._handle_kcp(payload, addr)
        elif payload[:1] and payload[0] in (0x80, 0x81, 0x82, 0x83):
            inners = [payload]
        for inner in inners:
            self.rtp_cache.append(inner)
            while len(self.rtp_cache) > 256:
                self.rtp_cache.pop(0)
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

    def _handle_kcp(self, data: bytes,
                    addr: tuple[str, int]) -> list[bytes]:
        """ACK a KCP segment and return payloads ready for the viewer.

        Out-of-order segments are buffered.  Payloads are released strictly in
        KCP sequence order so the viewer's HEVC access units are assembled from
        a contiguous RTP stream.  `una` only covers contiguous segments; the
        camera's KCP stack retransmits the holes.
        """
        if len(data) < KCP_HEADER_SIZE:
            return []
        try:
            conv, cmd, frg, wnd, ts, sn, una, length = KCP_HEADER.unpack_from(data)
        except struct.error:
            return []
        if length > len(data) - KCP_HEADER_SIZE:
            return []
        payload = data[KCP_HEADER_SIZE:KCP_HEADER_SIZE + length]
        self._sample_payload(addr, "kcp", payload)
        state = self.kcp.setdefault(addr, KcpState(conv=conv))
        state.conv = conv
        state.packets += 1

        if cmd == IKCP_CMD_PUSH:
            if state.packets and state.packets % 500 == 0:
                log.info("KCP stats %s pkts=%s fwd=%s rtx=%s nack=%s skips=%s pending=%s",
                         addr, state.packets, state.forwarded,
                         state.retransmits, state.nacks, state.gap_skips,
                         len(state.pending))
            if not state.started:
                state.started = True
                state.next_sn = sn
            if not state.logged:
                state.logged = True
                log.info("KCP from camera %s conv=%s first sn=%s len=%s",
                         addr, conv, sn, length)
            if sn < state.next_sn:
                # Retransmit of a segment already delivered (or a duplicate).
                state.retransmits += 1
                self._send_ack(addr, conv, sn, state.next_sn)
                return []
            if payload:
                state.pending[sn] = payload
            # ACK the segment but keep `una` at the first hole so KCP resends.
            self._send_ack(addr, conv, sn, state.next_sn)
            return self._drain_kcp(addr, state)
        if cmd == IKCP_CMD_WASK:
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
        return []

    def _drain_kcp(self, addr: tuple[str, int],
                   state: KcpState) -> list[bytes]:
        """Release contiguous buffered payloads, with a bounded gap wait."""
        if state.pending and state.next_sn not in state.pending:
            now = time.monotonic()
            if not state.gap_since:
                state.gap_since = now
            # ciapp runs KCP with nodelay=1: its sender ignores ACKs and
            # relies on receiver NACKs.  Ask for the missing segment
            # explicitly (cmd 85, `una` carries the wanted sn).
            if now - state.last_nack >= 0.10:
                state.last_nack = now
                state.nacks += 1
                self._send_nack(addr, state.conv, state.next_sn,
                                max(state.pending))
            if now - state.gap_since >= KCP_GAP_TIMEOUT:
                # The retransmission never came: skip to the oldest held
                # segment so playback resumes.  The viewer will see an RTP
                # sequence jump and drop the damaged access unit.
                state.next_sn = min(state.pending)
                state.gap_skips += 1
                state.gap_since = 0.0
                log.warning("KCP gap skip -> sn=%s on %s (skips=%s)",
                            state.next_sn, addr, state.gap_skips)
        out: list[bytes] = []
        while state.next_sn in state.pending:
            out.append(state.pending.pop(state.next_sn))
            state.next_sn += 1
        if out:
            state.gap_since = 0.0
            state.forwarded += len(out)
        while len(state.pending) > KCP_WINDOW:
            oldest = min(state.pending)
            state.pending.pop(oldest, None)
            state.next_sn = oldest + 1
        return out

    def _handle_speak(self, data: bytes, addr: tuple[str, int]) -> None:
        """Relay the camera's speaker channel.

        The camera's talkback receiver (`thread_rtp_recv_main` 0x5288c) owns an
        unbound UDP socket.  Its first `sendto` is the 0x90 `cmd:sync` with
        `from=3`; that source address is the *only* place talkback RTP can be
        delivered.  Learn it here instead of using the video protocol's
        camera_addr (which is the KCP socket and is not the speaker).
        """
        if data[:1] == b"\x90":
            try:
                msg = json.loads(_xor_decode(data[12:]).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                msg = {}
            # The camera's speaker thread is the only 0x90 sender.  Before it
            # is armed it sends cmd:"sync" from:3 every 100 ms; afterwards it
            # sends cmd:"listener-heartbeat" every 5 s.  Learn from both.
            from_camera = bool(
                (settings.camera_ip and addr[0] == settings.camera_ip)
                or int(msg.get("from", 0)) == 3
                or msg.get("cmd") == "listener-heartbeat"
            )
            if from_camera:
                self.camera_sync_addr = addr
                if not self.speaker_logged:
                    self.speaker_logged = True
                    log.info("speaker socket from camera %s (%s)",
                             addr, msg.get("cmd", "?"))
                return
        if settings.camera_ip and addr[0] == settings.camera_ip:
            # Camera-originated RTCP/etc. on the speaker port: no viewer needs it.
            return
        target = self.camera_sync_addr
        if target is None:
            if not self.audio_wait_logged:
                self.audio_wait_logged = True
                log.info("speaker target unknown; dropping talkback from %s", addr)
            return
        if self.transport is None:
            return
        if data[:1] in (b"\x80", b"\x81", b"\x82", b"\x83"):
            self.audio_packets += 1
            if self.audio_packets in (1, 100):
                try:
                    (settings.data_dir / "amr_frame.bin").write_bytes(data[12:])
                    log.info("dumped AMR frame %s len=%s",
                             self.audio_packets, len(data) - 12)
                except OSError:
                    pass
            if self.audio_packets <= 3 or self.audio_packets % 500 == 0:
                log.info("audio RTP %s -> %s len=%s seq=%s pt=%s pkts=%s",
                         addr, target, len(data),
                         int.from_bytes(data[2:4], "big"),
                         data[1] & 0x7f, self.audio_packets)
        elif not self.audio_sync_logged:
            self.audio_sync_logged = True
            log.info("audio sync/control %s -> %s len=%s first=%s",
                     addr, target, len(data), data[:8].hex())
        try:
            self.transport.sendto(data, target)
        except OSError as exc:
            log.warning("audio forward error %s -> %s: %s", addr, target, exc)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if not data:
            return
        if self.audio_peer is not None:
            return self._handle_speak(data, addr)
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
                payloads: list[bytes] = []
                if is_kcp:
                    payloads = self._handle_kcp(data, addr)
                elif data[0] in (0x80, 0x81, 0x82, 0x83):
                    # Plain RTP fallback (relay mode disabled).
                    payloads = [data]
                for payload in payloads:
                    self.rtp_cache.append(payload)
                    while len(self.rtp_cache) > 256:
                        self.rtp_cache.pop(0)
                    # Camera -> viewer: KCP carries a complete RTP packet.
                    for peer in list(self.peers):
                        if peer == addr:
                            continue
                        try:
                            self.transport.sendto(payload, peer)  # type: ignore[union-attr]
                        except OSError:
                            self.peers.discard(peer)
                if payloads:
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
                targets: set[tuple[str, int]] = set()
                if self.camera_sync_addr:
                    targets.add(self.camera_sync_addr)
                if self.camera_addr:
                    targets.add(self.camera_addr)
                if not targets and settings.camera_ip:
                    targets.add((settings.camera_ip, self.port))
                for target in targets:
                    self.transport.sendto(data, target)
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
            video_proto = vt.get_protocol()
            speak_proto = st.get_protocol()
            if isinstance(speak_proto, RelayProtocol):
                speak_proto.audio_peer = video_proto  # type: ignore[assignment]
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

    def _camera_control_target(
        self, session: Session
    ) -> tuple[asyncio.DatagramTransport | None, tuple[str, int] | None]:
        """Where ciapp's relay-control JSON must be delivered.

        `check_app_client_count` (0x52550) runs on the camera's speaker
        receiver thread, which owns the socket that sends the 0x90 sync /
        listener-heartbeat.  Sending `relay_enable` to the video port does
        nothing: the camera is not listening there.  Prefer the speak
        protocol's learned camera address.
        """
        video = session.transports[0].get_protocol()
        speak = (session.transports[1].get_protocol()
                 if len(session.transports) > 1 else None)
        target = getattr(speak, "camera_sync_addr", None)
        if target:
            return session.transports[1], target
        target = (getattr(video, "camera_sync_addr", None)
                  or getattr(video, "camera_addr", None))
        if target:
            return session.transports[0], target
        if settings.camera_ip:
            return session.transports[0], (settings.camera_ip, session.video_port)
        return None, None

    def send_to_camera(self, peer: str, data: bytes) -> None:
        """Send a viewer NAT-punch/control datagram to the camera."""
        session = self.sessions.get(peer)
        if session is None:
            return
        transport, target = self._camera_control_target(session)
        if transport is None or target is None:
            return
        try:
            transport.sendto(data, target)
        except OSError:
            pass

    def send_relay_control(self, peer: str) -> None:
        """Enable ciapp's relay/KCP sender for an active session."""
        session = self.sessions.get(peer)
        if session is None:
            return
        transport, target = self._camera_control_target(session)
        if transport is None or target is None:
            return
        try:
            transport.sendto(relay_control_json(1), target)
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
