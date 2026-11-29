package com.the412banner.aiwitviewer.data

import android.content.Context
import android.graphics.Bitmap
import android.net.ConnectivityManager
import android.util.Log
import cn.coderfly.ezmediautils.EZMediaUtils
import com.the412banner.aiwitviewer.BuildConfig
import com.eken.doorbell.p2p.P2PSession
import com.eken.nat.Nat
import kotlinx.coroutines.*
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import org.json.JSONException
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.SocketTimeoutException
import java.security.MessageDigest
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

/**
 * Drives one camera's live preview end-to-end:
 *   - P2PSession.loginP2P(...) once with the p2p+stun servers from list_v2.config
 *   - P2PSession.addListener(P2PClientCall) once
 *   - per camera: cache the `pk` from the cmd-server's `preview-start` reply,
 *     then connectToPeer(deviceSn)
 *   - on p2pReceiveDataCall(sn, bytes, len): parse with n1.c.k(bytes, pk),
 *     feed n1.a jitter buffer, poll complete frames, decode each with
 *     EZMediaUtils.decode*FrameWithData → Bitmap
 *   - emit Bitmaps via a per-device StateFlow that UI can render
 *
 * This is the "stretch goal first frame" path. Audio + two-way intercom are
 * intentionally left for later — video bitmaps only.
 */
class LiveSession(private val context: Context) {

    companion object {
        private const val TAG = "LiveSession"
        // From AIWIT's y1.e (XOR transform applied to cloud-relay UDP payloads).
        private val XOR_KEY = "jq_Q#`@Ui{&Nx:1HVMrvw\$zKT[GX<9Wg".toByteArray(Charsets.US_ASCII)
        // Same salt as the cmd-server signing (DoorbellApplication.f13706c).
        private const val CMD_SIGN_SALT = "eead%Hb27Zf\$v#vG"
    }

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private class RxStats(var rxBytes: Int = 0, var rxTotal: Long = 0, var parseOk: Int = 0, var parseNull: Int = 0)
    private val rxStats = mutableMapOf<String, RxStats>()
    @Volatile private var activeDeviceSn: String? = null
    @Volatile private var activePk: String? = null
    private val pkByDevice = mutableMapOf<String, String>()
    private val sessionByDevice = mutableMapOf<String, n1.a>()
    private val pollerJobs = mutableMapOf<String, Job>()
    private val frameFlows = mutableMapOf<String, MutableStateFlow<Bitmap?>>()
    // Direct H.264/H.265 decode path.  The vendored n1.a assembler can hang on
    // the first HEVC frame, so keep the parameter sets here and feed the native
    // decoder directly from n1.c.k() output.
    // HEVC depacketizer: VPS/SPS/PPS by NAL type, FU reassembly, and
    // access-unit assembly keyed by the RTP timestamp.
    private val hevcParams = mutableMapOf<String, MutableMap<Int, ByteArray>>()
    private val hevcDecoders = mutableMapOf<String, HevcDecoder>()
    private val audioPlayers = mutableMapOf<String, AacAudioPlayer>()
    private val fuBuffer = mutableMapOf<String, ByteArrayOutputStream>()
    private val auBuffer = mutableMapOf<String, ByteArrayOutputStream>()
    private val auTs = mutableMapOf<String, Long>()
    private val auHasKey = mutableMapOf<String, Boolean>()
    // Set when an RTP sequence hole is seen.  The pending access unit is
    // incomplete, and every later P-frame references a broken picture, so
    // drop AUs until a complete keyframe arrives.
    private val needKeyframe = mutableSetOf<String>()
    // The camera can keep encrypting with the previous session key for a few
    // frames after a new preview-start.  Try recent keys when decrypt fails.
    private val pkHistory = mutableMapOf<String, MutableList<String>>()
    private val effectivePk = mutableMapOf<String, String>()
    private val decodedOnce = mutableMapOf<String, Boolean>()
    // Keys the camera is known to retain between sessions/recordings.
    private val fallbackPks = listOf(
        "XDnWeKsM", "Y9e1NSvt", "uIFtAGLJ", "TiDBTeTM",
        "x-vlLS1Q", "yNzX3fad", "QfGXMXQdGn5dveWS",
    )
    private val connectedFlows = mutableMapOf<String, MutableStateFlow<Boolean>>()
    @Volatile private var loggedIn = false
    @Volatile private var listener: P2PSession.P2PClientCall? = null
    @Volatile private var appSn: String? = null

    /** Public flow of the latest decoded Bitmap for a given camera. */
    fun frames(deviceSn: String): StateFlow<Bitmap?> = frameFlows.getOrPut(deviceSn) { MutableStateFlow(null) }
    fun connected(deviceSn: String): StateFlow<Boolean> = connectedFlows.getOrPut(deviceSn) { MutableStateFlow(false) }

    /** Call once after REST login completes (config available). Safe to call repeatedly. */
    fun bootstrap(appSn: String, config: ConnectionConfig) {
        if (loggedIn) return
        this.appSn = appSn

        // The local backend relays video over a plain UDP socket and does not
        // implement the vendor P2P protocol. Skip loginP2P/connectToPeer in
        // that mode; the UDP receiver below is the media path.
        if (BuildConfig.AIWIT_LOCAL_BACKEND) {
            loggedIn = true
            return
        }

        // AIWIT (o1/u0.java:3049) prefers p2p_encrypt_servers if present,
        // regardless of enable_tls_encryption. The boolean is just an "encrypted
        // mode" hint that gets passed to setEncrypt(true) immediately before
        // loginP2P. Skipping setEncrypt was the bug in the first attempt — the
        // native lib defaults to plain mode and the TLS relay silently drops
        // un-encrypted handshakes.
        val encrypted = config.p2p_encrypt_servers.isNotEmpty()
        val p2pServers = if (encrypted) config.p2p_encrypt_servers else config.p2p_servers
        val p2p = p2pServers.firstOrNull() ?: HostPort("192.168.1.239", 37051)
        val stun = config.stun_servers.firstOrNull() ?: HostPort("", 0)

        // Kick the lib's internal NAT-discovery loop. AIWIT calls this in
        // DevicePreview to display the NAT type, but it appears the side effect
        // of triggering NAT discovery is what populates the relay-peer table.
        val natType = try { Nat.getNatType() } catch (t: Throwable) { Log.w(TAG, "Nat.getNatType threw", t); -1 }
        Log.i(TAG, "Nat.getNatType() = $natType (pre-bootstrap)")

        Log.i(TAG, "P2P setEncrypt($encrypted) + loginP2P apkId=$appSn p2p=${p2p.ip}:${p2p.port} stun=${stun.ip}:${stun.port}")
        val session = P2PSession.getInstance(context)
        try {
            session.setEncrypt(encrypted)
            session.loginP2P(appSn, p2p.ip, p2p.port, stun.ip, stun.port)
        } catch (t: Throwable) {
            Log.e(TAG, "loginP2P threw", t)
            return
        }

        val cb = object : P2PSession.P2PClientCall {
            override fun p2pConnected(sn: String?, ok: Boolean) {
                Log.i(TAG, "p2pConnected sn=$sn ok=$ok")
                if (sn != null) connectedFlows.getOrPut(sn) { MutableStateFlow(false) }.value = ok
            }
            @Throws(JSONException::class, IOException::class)
            override fun p2pReceiveDataCall(sn: String?, bytes: ByteArray?, len: Int) {
                if (bytes == null) return
                // AIWIT's listener IGNORES sn AND len; it just runs n1.c.k(bArr, pk)
                // on the full byte[]. `len` appears to be a packet-type flag (0/1),
                // not a byte count. So we log bytes.size, not len.
                val activeSn = activeDeviceSn
                val pk = activePk
                val stats = rxStats.getOrPut(activeSn ?: "no-active") { RxStats() }
                stats.rxBytes++
                stats.rxTotal += bytes.size
                // Sample first 16 bytes of the first 5 packets per session so we
                // can see the actual framing on the wire.
                if (stats.rxBytes <= 5) {
                    val hex = bytes.take(minOf(bytes.size, 16))
                        .joinToString(" ") { "%02x".format(it.toInt() and 0xff) }
                    Log.i(TAG, "RX hex#${stats.rxBytes} len-arg=$len bytes.size=${bytes.size} sn=$sn first16=[$hex]")
                }
                if (activeSn == null) return
                val frame = try {
                    n1.c.k(bytes, pk)
                } catch (t: Throwable) {
                    Log.w(TAG, "n1.c.k threw", t); return
                }
                if (frame == null) {
                    stats.parseNull++
                } else {
                    stats.parseOk++
                    val buf = sessionByDevice.getOrPut(activeSn) { n1.a() }
                    buf.f(frame)
                }
                if (stats.rxBytes % 50 == 0) {
                    Log.i(TAG, "RX active=$activeSn (cb-sn=$sn): ${stats.rxBytes} cbs, totalBytes=${stats.rxTotal}, parsed=${stats.parseOk}, null=${stats.parseNull}, pk=${pk?.take(6)}...")
                }
            }
        }
        listener = cb
        session.addListener(cb)
        loggedIn = true

        // Periodically poll Nat.getNatType() and P2PSession.getNatType() — AIWIT
        // does this once per second (visible as `natType... 0` in libVCTP2P logs).
        // Without these polls the lib's internal NAT machinery appears to stall.
        scope.launch {
            while (currentCoroutineContext().isActive) {
                try {
                    val nt1 = Nat.getNatType()
                    val nt2 = session.getNatType()
                    if (Math.random() < 0.05) Log.d(TAG, "nat poll: nat=$nt1 p2p=$nt2 speed=${session.getSpeed()}")
                } catch (_: Throwable) {}
                delay(1000)
            }
        }
    }

    private val connectJobs = mutableMapOf<String, Job>()
    private val udpReceiverJobs = mutableMapOf<String, Job>()
    // pk used by the running UDP receiver.  A new camera session carries a new
    // pk; the receiver must be restarted so n1.c.k decrypts with it.
    private val udpReceiverPk = mutableMapOf<String, String>()
    private val udpReceiverNet = mutableMapOf<String, Long>()
    private val udpEperm = java.util.concurrent.ConcurrentHashMap.newKeySet<String>()
    private val seenSeqs = mutableMapOf<String, MutableSet<Int>>()
    private val seenAudioSeqs = mutableMapOf<String, MutableSet<Int>>()
    private val lastVideoSeq = mutableMapOf<String, Int>()
    private val relayIpByDevice = mutableMapOf<String, String>()
    private val speakPortByDevice = mutableMapOf<String, Int>()
    private val talkbackSenders = mutableMapOf<String, TalkbackSender>()

    /**
     * Hand off the cmd-server's `wakeup`/`preview-start` reply. The reply
     * carries the per-session AES key (pk), the cloud-relay IP, and per-stream
     * UDP ports. The actual video bytes do NOT come through `p2pReceiveDataCall`;
     * AIWIT's `LiveViewForTwoWayIntercom.f.run` opens its own DatagramSocket and
     * receives directly from `cloudIp:videoPort`, sending a periodic XOR-wrapped
     * `cmd:sync` packet as a NAT punch.
     */
    fun onPreviewStartReply(deviceSn: String, pk: String, cloudIp: String, videoPort: Int, speakPort: Int = 0) {
        val firstForThisSn = activeDeviceSn != deviceSn
        activeDeviceSn = deviceSn
        activePk = pk
        pkByDevice[deviceSn] = pk
        relayIpByDevice[deviceSn] = cloudIp
        if (speakPort > 0) speakPortByDevice[deviceSn] = speakPort
        val hist = pkHistory.getOrPut(deviceSn) { mutableListOf() }
        if (pk !in hist) hist.add(0, pk)
        while (hist.size > 4) hist.removeAt(hist.lastIndex)
        if (firstForThisSn) {
            resetStreamState(deviceSn)
        }
        Log.i(TAG, "onPreviewStartReply $deviceSn pk=$pk cloudIp=$cloudIp video_port=$videoPort speak_port=$speakPort firstTime=$firstForThisSn")

        val session = P2PSession.getInstance(context)

        sessionByDevice.getOrPut(deviceSn) { n1.a() }
        pollerJobs.getOrPut(deviceSn) {
            scope.launch { pollFramesLoop(deviceSn) }
        }

        // Keep the libVCTP2P connection going — AIWIT uses it for control messages
        // (heartbeats, intercom signalling) while the video flows over the
        // separate UDP socket below.
        if (firstForThisSn && !BuildConfig.AIWIT_LOCAL_BACKEND) {
            try { session.disconnectToPeer(deviceSn) } catch (_: Throwable) {}
            try {
                session.connectToPeer(deviceSn)
                Log.i(TAG, "$deviceSn connectToPeer called once")
            } catch (t: Throwable) {
                Log.e(TAG, "connectToPeer threw", t)
            }
        }

        // Start the cloud-relay UDP video receiver for this camera, exactly once
        // per session. AIWIT's `f3()` gates the same way via the `f15993q0` flag,
        // because cancel-and-restart blows away the NAT-mapped local port that
        // the cloud is already streaming to.
        if (cloudIp.isNotBlank() && videoPort > 0) {
            val existing = udpReceiverJobs[deviceSn]
            val pkChanged = udpReceiverPk[deviceSn] != pk
            val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
            val netId = cm.activeNetwork?.networkHandle ?: 0L
            val netChanged = udpReceiverNet[deviceSn] != netId || udpEperm.remove(deviceSn)
            if (existing == null || !existing.isActive || pkChanged || netChanged) {
                if (existing?.isActive == true) {
                    Log.i(TAG, "UDP video receiver for $deviceSn restarting pkChanged=$pkChanged netChanged=$netChanged")
                    existing.cancel()
                }
                udpReceiverPk[deviceSn] = pk
                udpReceiverNet[deviceSn] = netId
                udpReceiverJobs[deviceSn] = scope.launch {
                    runUdpVideoSupervisor(deviceSn, cloudIp, videoPort, pk, speakPort)
                }
            } else {
                Log.i(TAG, "UDP video receiver for $deviceSn already running — same pk/net")
            }
        }
    }

    /**
     * Push-to-talk.  The vendor app sends G.711A RTP (PT 107, plaintext)
     * to the relay's speak port; the relay forwards it to the camera.
     */
    fun setTalkback(deviceSn: String, active: Boolean) {
        if (!active) {
            talkbackSenders.remove(deviceSn)?.stop()
            return
        }
        val ip = relayIpByDevice[deviceSn]
        val port = speakPortByDevice[deviceSn] ?: 0
        if (ip.isNullOrBlank() || port <= 0) {
            Log.w(TAG, "talkback requested before preview-start for $deviceSn")
            return
        }
        if (talkbackSenders[deviceSn]?.isRunning == true) return
        val sender = TalkbackSender(ip, port)
        talkbackSenders[deviceSn] = sender
        sender.start()
    }

    /** Test helper: emit a 1 kHz tone instead of microphone audio. */
    fun startTestTone(deviceSn: String, active: Boolean) {
        talkbackSenders.remove(deviceSn)?.stop()
        if (!active) return
        val ip = relayIpByDevice[deviceSn]
        val port = speakPortByDevice[deviceSn] ?: 0
        if (ip.isNullOrBlank() || port <= 0) {
            Log.w(TAG, "test tone requested before preview-start for $deviceSn")
            return
        }
        val sender = TalkbackSender(ip, port, testTone = true)
        talkbackSenders[deviceSn] = sender
        sender.start()
    }

    fun stop(deviceSn: String) {
        talkbackSenders.remove(deviceSn)?.stop()
        pollerJobs.remove(deviceSn)?.cancel()
        connectJobs.remove(deviceSn)?.cancel()
        udpReceiverJobs.remove(deviceSn)?.cancel()
        udpReceiverPk.remove(deviceSn)
        udpReceiverNet.remove(deviceSn)
        effectivePk.remove(deviceSn)
        seenSeqs.remove(deviceSn)
        lastVideoSeq.remove(deviceSn)
        hevcDecoders.remove(deviceSn)?.release()
        audioPlayers.remove(deviceSn)?.release()
        if (!BuildConfig.AIWIT_LOCAL_BACKEND) {
            try { P2PSession.getInstance(context).disconnectToPeer(deviceSn) } catch (_: Throwable) {}
        }
        connectedFlows[deviceSn]?.value = false
        frameFlows[deviceSn]?.value = null
    }

    private fun resetStreamState(deviceSn: String) {
        decodedOnce.remove(deviceSn)
        auBuffer.remove(deviceSn)
        auTs.remove(deviceSn)
        auHasKey.remove(deviceSn)
        fuBuffer.remove(deviceSn)
        effectivePk.remove(deviceSn)
        seenSeqs.remove(deviceSn)
        lastVideoSeq.remove(deviceSn)
        hevcParams.remove(deviceSn)
        needKeyframe.remove(deviceSn)
        seenAudioSeqs.remove(deviceSn)
    }

    private fun dropPendingAccessUnit(deviceSn: String) {
        auBuffer.remove(deviceSn)
        auTs.remove(deviceSn)
        auHasKey.remove(deviceSn)
        fuBuffer.remove(deviceSn)
    }

    private suspend fun runUdpVideoSupervisor(deviceSn: String, cloudIp: String,
                                              port: Int, pk: String, speakPort: Int) {
        while (currentCoroutineContext().isActive) {
            resetStreamState(deviceSn)
            try {
                runUdpVideoReceiver(deviceSn, cloudIp, port, pk, speakPort)
            } catch (t: Throwable) {
                if (t is CancellationException) break
                Log.w(TAG, "UDP receiver crashed: ${t.message}", t)
            }
            if (!currentCoroutineContext().isActive) break
            delay(800)
        }
    }

    private suspend fun runUdpVideoReceiver(deviceSn: String, cloudIp: String, port: Int, pk: String, speakPort: Int = 0) = coroutineScope {
        val sn = appSn ?: run { Log.w(TAG, "no appSn yet, can't start UDP receiver"); return@coroutineScope }
        var socket: DatagramSocket? = null
        try {
            socket = DatagramSocket()
            socket.soTimeout = 250
        } catch (t: Throwable) {
            Log.e(TAG, "DatagramSocket open failed", t); return@coroutineScope
        }
        val addr = try { InetAddress.getByName(cloudIp) } catch (t: Throwable) {
            Log.e(TAG, "resolve $cloudIp failed", t); socket.close(); return@coroutineScope
        }
        Log.i(TAG, "UDP video receiver up: localPort=${socket.localPort} → $cloudIp:$port pk=${pk.take(6)}…")

        val rxPkts = AtomicInteger(0)
        val rxBytes = AtomicLong(0L)
        val rtpParsed = AtomicInteger(0)
        val rtpNull = AtomicInteger(0)
        val lastRx = AtomicLong(System.currentTimeMillis())

        // NAT-punch keepalive: send a `cmd:sync` packet every 2s so the cloud
        // relay can map us back through NAT.
        val natJob = launch {
            while (isActive) {
                try {
                    val pkt = buildSyncPacket(sn, deviceSn, from = 1)
                    socket.send(DatagramPacket(pkt, pkt.size, addr, port))
                } catch (t: Throwable) {
                    Log.w(TAG, "sync send to $cloudIp:$port failed: ${t.message}")
                    if (t.message?.contains("EPERM") == true) udpEperm.add(deviceSn)
                }
                if (rxPkts.get() > 0 &&
                    System.currentTimeMillis() - lastRx.get() > 4000) {
                    Log.w(TAG, "no UDP for 4s — restarting receiver for $deviceSn")
                    try { socket.close() } catch (_: Throwable) {}
                    return@launch
                }
                delay(500)
            }
        }

        // RDSession heartbeat: AIWIT's `class w` sends a `cmd:rdsession-heartbeat`
        // JSON every 1-5s on the speak port carrying packet counters. The cloud
        // appears to gate continued streaming on these — without them, after
        // ~4 packets it stops sending video. Skip if no speak_port plumbed yet.
        val heartbeatJob = if (speakPort > 0) launch {
            var speakSocket: DatagramSocket? = null
            try {
                speakSocket = DatagramSocket()
                Log.i(TAG, "rdsession-heartbeat sender up: localPort=${speakSocket.localPort} → $cloudIp:$speakPort")
                while (isActive) {
                    try {
                        val sync2 = buildSyncPacket(sn, deviceSn, from = 2)
                        speakSocket.send(DatagramPacket(sync2, sync2.size, addr, speakPort))
                        val pkt = buildRdSessionHeartbeatPacket(
                            sn, deviceSn,
                            rxBytes.get(), rxPkts.get().toLong(),
                            rtpParsed.get().toLong()
                        )
                        speakSocket.send(DatagramPacket(pkt, pkt.size, addr, speakPort))
                    } catch (t: Throwable) {
                        Log.w(TAG, "rdsession-heartbeat send to $cloudIp:$speakPort failed: ${t.message}")
                        if (t.message?.contains("EPERM") == true) udpEperm.add(deviceSn)
                    }
                    delay(1000)
                }
            } finally { try { speakSocket?.close() } catch (_: Throwable) {} }
        } else null

        var lastLog = System.currentTimeMillis()
        val buf = ByteArray(1600)
        try {
            while (isActive) {
                val datagram = DatagramPacket(buf, buf.size)
                try {
                    socket.receive(datagram)
                } catch (e: SocketTimeoutException) { continue }
                catch (t: Throwable) {
                    if (!isActive || socket.isClosed) break
                    Log.w(TAG, "udp recv error: ${t.message}"); delay(50); continue
                }
                val n = rxPkts.incrementAndGet()
                lastRx.set(System.currentTimeMillis())
                rxBytes.addAndGet(datagram.length.toLong())
                val raw = datagram.data.copyOf(datagram.length)
                val decoded = xorDecodeIfNeeded(raw)
                if (n <= 30) {
                    val rawHex = raw.take(16).joinToString(" ") { "%02x".format(it.toInt() and 0xff) }
                    val decHex = decoded?.take(16)?.joinToString(" ") { "%02x".format(it.toInt() and 0xff) } ?: "<null>"
                    Log.i(TAG, "udp rx#$n raw len=${raw.size} first16=[$rawHex] -> dec len=${decoded?.size ?: -1} first16=[$decHex]")
                }
                if (decoded == null) continue
                if (decoded.size < 12) continue
                val isRtp = decoded[0] in 0x80.toByte()..0x83.toByte()
                if (!isRtp) continue
                val rxPk = effectivePk[deviceSn] ?: pk
                var frame = try { n1.c.k(decoded, rxPk) } catch (t: Throwable) {
                    Log.w(TAG, "n1.c.k threw on udp pkt: ${t::class.java.simpleName}: ${t.message}", t); null
                }
                if (n <= 3) {
                    val cands = listOf(pk) + fallbackPks
                    for (cand in cands.distinct()) {
                        val f = try { n1.c.k(decoded, cand) } catch (_: Throwable) { null }
                        val p = try { f?.l() } catch (_: Throwable) { null }
                        val hex = p?.take(8)?.joinToString(" ") { "%02x".format(it.toInt() and 0xff) } ?: "-"
                        Log.i(TAG, "$deviceSn key-cand ${cand.take(8)} pkt#$n type=${f?.i()} len=${p?.size ?: -1} first=[$hex]")
                    }
                }
                val rtpType = decoded[1].toInt() and 0x7f
                if ((rtpType == 96 || rtpType == 100) && !plausiblePayload(frame)) {
                    val candidates = (pkHistory[deviceSn] ?: emptyList()) + fallbackPks
                    for (oldPk in candidates) {
                        if (oldPk == rxPk) continue
                        val f = try { n1.c.k(decoded, oldPk) } catch (_: Throwable) { null }
                        if (plausiblePayload(f)) {
                            frame = f
                            effectivePk[deviceSn] = oldPk
                            Log.i(TAG, "$deviceSn locking RTP key to ${oldPk.take(6)}…")
                            break
                        }
                    }
                }
                if (n in 3..10) {
                    val payloadLen = try { frame?.l()?.size } catch (_: Throwable) { -2 }
                    val type = try { frame?.i() } catch (_: Throwable) { -2 }
                    Log.i(TAG, "udp pkt#$n n1.c.k => ${if (frame == null) "NULL" else "type=$type seq=${frame.m()} payload-len=$payloadLen"}")
                }
                if (frame == null) {
                    rtpNull.incrementAndGet()
                } else {
                    rtpParsed.incrementAndGet()
                    val frameType = try { frame.i() } catch (_: Throwable) { -1 }
                    val isAudio = frameType == 97 || frameType == 95 || frameType == 105
                    val seq = try { frame.m() } catch (_: Throwable) { -1 }
                    if (seq >= 0) {
                        // Audio and video have independent RTP sequence spaces.
                        val seen = (if (isAudio) seenAudioSeqs else seenSeqs)
                            .getOrPut(deviceSn) { mutableSetOf() }
                        if (!seen.add(seq)) {
                            // A second receiver loop received the same packet.
                            continue
                        }
                        if (seen.size > 2048) seen.clear()
                    }
                    if (frameType == 96 || frameType == 100) {
                        decodeDirect(deviceSn, frame, frameType)
                    } else if (isAudio) {
                        val p = try { frame.l() } catch (_: Throwable) { null }
                        if (p != null && p.isNotEmpty()) {
                            audioPlayers.getOrPut(deviceSn) {
                                AacAudioPlayer(
                                    context.getExternalFilesDir(null)?.let {
                                        java.io.File(it, "aac_live.pcm")
                                    }
                                )
                            }
                                .submit(p)
                        }
                    }
                }
                val now = System.currentTimeMillis()
                if (now - lastLog > 2000) {
                    Log.i(TAG, "udp $deviceSn: pkts=${rxPkts.get()} bytes=${rxBytes.get()} rtp-parsed=${rtpParsed.get()} rtp-null=${rtpNull.get()}")
                    lastLog = now
                }
            }
        } finally {
            natJob.cancel()
            heartbeatJob?.cancel()
            try { socket.close() } catch (_: Throwable) {}
            Log.i(TAG, "UDP video receiver stopped for $deviceSn")
        }
    }

    /**
     * Inverse of y1.e.O: if the packet begins with the AIWIT relay marker 0x90,
     * drop the 12-byte header and XOR-decrypt the rest. Otherwise return the
     * packet unchanged.
     */
    private fun xorDecodeIfNeeded(data: ByteArray): ByteArray? {
        if (data.isEmpty()) return null
        if (data[0] != 0x90.toByte()) return data
        if (data.size <= 12) return null
        val out = ByteArray(data.size - 12)
        for (i in out.indices) {
            out[i] = (data[i + 12].toInt() xor XOR_KEY[i % XOR_KEY.size].toInt()).toByte()
        }
        return out
    }

    /**
     * Equivalent of `LiveViewForTwoWayIntercom.v2`: build a `cmd:sync` JSON,
     * sign it with the same MD5(salt+udid+cmd) scheme as the cmd-server, then
     * wrap it with `y1.e.O` (12-byte 0x90 header + XOR-encrypted body).
     */
    private fun buildSyncPacket(appSn: String, peerSn: String, from: Int): ByteArray {
        val k = "0" + md5Hex(CMD_SIGN_SALT + appSn + "sync")
        val json = JSONObject().apply {
            put("cmd", "sync")
            put("udid", appSn)
            put("peer", peerSn)
            put("type", "udp")
            put("k", k)
            put("from", from)
            put("kcp", 1)
            put("kcp_enable", 1)
            put("rtcp", 1)
        }.toString().toByteArray(Charsets.UTF_8)
        val encrypted = ByteArray(json.size)
        for (i in json.indices) {
            encrypted[i] = (json[i].toInt() xor XOR_KEY[i % XOR_KEY.size].toInt()).toByte()
        }
        val out = ByteArray(encrypted.size + 12)
        out[0] = 0x90.toByte()
        System.arraycopy(encrypted, 0, out, 12, encrypted.size)
        return out
    }

    /**
     * Mirror of `LiveViewForTwoWayIntercom.t2`: build a `cmd:rdsession-heartbeat`
     * JSON wrapped via y1.e.O. Sent on the speak port; AIWIT sends this every
     * 1-5s while a live view is open and the cloud appears to gate continued
     * streaming on receiving it.
     */
    private fun buildRdSessionHeartbeatPacket(
        appSn: String,
        peerSn: String,
        rxBytes: Long,
        rxPackets: Long,
        parsedPackets: Long,
    ): ByteArray {
        val json = JSONObject().apply {
            put("cmd", "rdsession-heartbeat")
            put("udid", appSn)
            put("peer", peerSn)
            put("type", "udp")
            put("net_mode", 1)
            put("speed", (rxBytes / 1024L) / 5L)
            put("packet_loss", 0.0)
            put("receive_video_count", rxPackets)
            put("miss_video_count", 0L)
            put("parser_video_count", parsedPackets)
            put("surface_video_count", parsedPackets)
        }.toString().toByteArray(Charsets.UTF_8)
        val encrypted = ByteArray(json.size)
        for (i in json.indices) {
            encrypted[i] = (json[i].toInt() xor XOR_KEY[i % XOR_KEY.size].toInt()).toByte()
        }
        val out = ByteArray(encrypted.size + 12)
        out[0] = 0x90.toByte()
        System.arraycopy(encrypted, 0, out, 12, encrypted.size)
        return out
    }

    private fun md5Hex(s: String): String {
        val md = MessageDigest.getInstance("MD5")
        val digest = md.digest(s.toByteArray(Charsets.UTF_8))
        val sb = StringBuilder(32)
        for (b in digest) sb.append("%02x".format(b.toInt() and 0xff))
        return sb.toString()
    }

    private fun rtpNalType(data: ByteArray, hevc: Boolean): Int {
        if (data.isEmpty()) return -1
        val h = data[0].toInt() and 0xff
        return if (hevc) (h ushr 1) and 0x3f else h and 0x1f
    }

    private fun plausiblePayload(frame: n1.c?): Boolean {
        if (frame == null) return false
        val p = try { frame.l() } catch (_: Throwable) { null } ?: return false
        if (p.isEmpty()) return false
        val t = try { frame.i() } catch (_: Throwable) { -1 }
        val n = rtpNalType(p, t == 100)
        return if (t == 100) n in setOf(0, 1, 16, 19, 20, 21, 32, 33, 34, 39, 40, 48, 49)
        else n in 1..12
    }

    private fun annexB(nal: ByteArray): ByteArray = ByteArray(4 + nal.size).also {
        it[3] = 1
        System.arraycopy(nal, 0, it, 4, nal.size)
    }

    private fun storeHevcParam(deviceSn: String, nal: ByteArray) {
        val t = (nal[0].toInt() ushr 1) and 0x3f
        if (t !in 32..34) return
        hevcParams.getOrPut(deviceSn) { mutableMapOf() }[t] = annexB(nal)
        Log.i(TAG, "$deviceSn saved HEVC parameter set nal=$t len=${nal.size}")
    }

    private fun hevcFormat(deviceSn: String): ByteArray? {
        val params = hevcParams[deviceSn] ?: return null
        val vps = params[32] ?: return null
        val sps = params[33] ?: return null
        val pps = params[34] ?: return null
        return vps + sps + pps
    }

    private fun handleHevcNal(deviceSn: String, nal: ByteArray, ts: Long) {
        if (nal.size < 2) return
        val t = (nal[0].toInt() ushr 1) and 0x3f
        if (t in 32..34) {
            storeHevcParam(deviceSn, nal)
            return
        }
        val key = t in 16..21
        if (hevcFormat(deviceSn) == null) {
            Log.d(TAG, "$deviceSn HEVC nal=$t waiting for parameter sets")
            return
        }
        val curTs = auTs[deviceSn]
        if (curTs != null && curTs != ts) flushAccessUnit(deviceSn)
        auTs[deviceSn] = ts
        if (key) auHasKey[deviceSn] = true
        auBuffer.getOrPut(deviceSn) { ByteArrayOutputStream() }.write(annexB(nal))
    }

    private var dumpedKeyAu = false

    private fun dumpKeyAu(data: ByteArray) {
        if (dumpedKeyAu) return
        dumpedKeyAu = true
        try {
            val f = java.io.File(context.getExternalFilesDir(null), "key.au")
            f.writeBytes(data)
            Log.i(TAG, "dumped key AU to ${f.absolutePath} (${data.size} bytes)")
        } catch (t: Throwable) {
            Log.w(TAG, "key AU dump failed: ${t.message}")
        }
    }

    private fun flushAccessUnit(deviceSn: String) {
        val buf = auBuffer.remove(deviceSn) ?: return
        val key = auHasKey.remove(deviceSn) == true
        val ts = auTs[deviceSn]
        if (buf.size() == 0) return
        if (!key && (decodedOnce[deviceSn] != true || needKeyframe.contains(deviceSn))) {
            Log.d(TAG, "$deviceSn drop AU ts=$ts (waiting for keyframe, ${buf.size()} bytes)")
            return
        }
        val fmt = hevcFormat(deviceSn) ?: return
        val data = fmt + buf.toByteArray()
        if (key) dumpKeyAu(data)
        val bmp = try {
            hevcDecoders.getOrPut(deviceSn) { HevcDecoder() }
                .decode(data, 1280, 720)
        } catch (t: Throwable) {
            Log.w(TAG, "HEVC decode threw", t); null
        }
        if (bmp != null) {
            decodedOnce[deviceSn] = true
            if (key) needKeyframe.remove(deviceSn)
            frameFlows.getOrPut(deviceSn) { MutableStateFlow<Bitmap?>(null) }.value = bmp
            Log.i(TAG, "$deviceSn direct decode ok ${bmp.width}x${bmp.height} ts=$ts key=$key au=${data.size}")
        } else {
            Log.d(TAG, "$deviceSn direct decode null ts=$ts key=$key au=${data.size} fmt=${fmt.size}")
        }
    }

    private fun handleHevcPayload(deviceSn: String, payload: ByteArray, ts: Long) {
        if (payload.size < 3) return
        val kind = (payload[0].toInt() and 0xff) ushr 1
        when (kind) {
            48 -> { // aggregation packet: 2-byte header + length-prefixed NALs
                var off = 2
                var count = 0
                while (off + 2 <= payload.size) {
                    val len = ((payload[off].toInt() and 0xff) shl 8) or
                        (payload[off + 1].toInt() and 0xff)
                    off += 2
                    if (len <= 0 || off + len > payload.size) break
                    handleHevcNal(deviceSn, payload.copyOfRange(off, off + len), ts)
                    off += len
                    count++
                }
                if (count == 0) {
                    val hex = payload.take(10).joinToString(" ") { "%02x".format(it.toInt() and 0xff) }
                    Log.d(TAG, "$deviceSn bad HEVC AP len=${payload.size} first=[$hex]")
                }
            }
            49 -> { // fragmentation unit: 3-byte header
                if (payload.size < 4) return
                val fu = payload[2].toInt() and 0xff
                val start = fu and 0x80 != 0
                val end = fu and 0x40 != 0
                val nalType = fu and 0x3f
                if (start) {
                    val bos = ByteArrayOutputStream()
                    val hdr = byteArrayOf(
                        ((nalType shl 1) or ((payload[1].toInt() ushr 5) and 1)).toByte(),
                        payload[1]
                    )
                    bos.write(hdr)
                    bos.write(payload, 3, payload.size - 3)
                    fuBuffer[deviceSn] = bos
                } else {
                    val bos = fuBuffer[deviceSn] ?: return
                    bos.write(payload, 3, payload.size - 3)
                }
                if (end) {
                    fuBuffer.remove(deviceSn)?.let {
                        handleHevcNal(deviceSn, it.toByteArray(), ts)
                    }
                }
            }
            else -> handleHevcNal(deviceSn, payload, ts)
        }
    }

    private fun decodeDirect(deviceSn: String, frame: n1.c, type: Int) {
        val payload = try { frame.l() } catch (t: Throwable) {
            Log.w(TAG, "frame.l() threw", t); return
        } ?: return
        if (payload.isEmpty()) return
        val ts = try { frame.o() } catch (_: Throwable) { 0L }
        val seq = try { frame.m() } catch (_: Throwable) { -1 }
        if (seq >= 0) {
            val prev = lastVideoSeq[deviceSn]
            if (prev != null && seq != ((prev + 1) and 0xffff)) {
                Log.w(TAG, "$deviceSn video seq gap $prev -> $seq; dropping AU, waiting for IDR")
                // Missing RTP packet: the pending access unit has a hole and
                // must not reach the decoder.  Its reference chain is broken
                // until the next keyframe.
                dropPendingAccessUnit(deviceSn)
                needKeyframe.add(deviceSn)
            }
            lastVideoSeq[deviceSn] = seq
        }
        if (payload.size <= 6 || System.currentTimeMillis() % 20 == 0L) {
            val hex = payload.take(10).joinToString(" ") { "%02x".format(it.toInt() and 0xff) }
            Log.d(TAG, "$deviceSn RTP type=$type len=${payload.size} ts=$ts first=[$hex]")
        }
        if (type == 96 || type == 100) {
            handleHevcPayload(deviceSn, payload, ts)
        }
    }

    private suspend fun pollFramesLoop(deviceSn: String) {
        Log.i(TAG, "pollFramesLoop start for $deviceSn")
        val buffer = sessionByDevice[deviceSn] ?: return
        var framesPolled = 0
        var framesDecoded = 0
        var decodeNulls = 0
        var lastLogAt = System.currentTimeMillis()
        while (currentCoroutineContext().isActive) {
            val item: n1.b? = buffer.e()
            if (item == null) {
                delay(15)
                val now = System.currentTimeMillis()
                if (now - lastLogAt > 2000) {
                    Log.i(TAG, "$deviceSn polled=$framesPolled decoded=$framesDecoded decode-null=$decodeNulls (empty d() this tick)")
                    lastLogAt = now
                }
                continue
            }
            framesPolled++
            val byteBuffer = try { item.b() } catch (t: Throwable) { Log.w(TAG, "item.b() threw", t); null }
            if (byteBuffer == null) continue
            val payload = ByteArray(byteBuffer.remaining()).also { byteBuffer.get(it) }
            // n1.b.f32191d is the RTP payload type copied from n1.c.i().
            // The BT60 live path uses 100 (H.265/HEVC); SD and older models
            // use 96 (H.264).  The camera's H.265 frames need the VPS/SPS/PPS
            // prefix stored in n1.a.f32166b, otherwise the native decoder
            // returns null on every frame.
            val payloadType = item.f32191d
            val format = buffer.f32166b
            val needsFormat = format != null && format.isNotEmpty() &&
                !(payload.size >= format.size && payload.copyOfRange(0, format.size).contentEquals(format))
            val decodePayload = if (needsFormat) {
                ByteArray(format.size + payload.size).also {
                    System.arraycopy(format, 0, it, 0, format.size)
                    System.arraycopy(payload, 0, it, format.size, payload.size)
                }
            } else payload
            if (framesPolled <= 8) {
                Log.i(TAG, "$deviceSn video frame#$framesPolled type=$payloadType key=${item.f32193f} size=${payload.size} fmt=${format?.size ?: 0} decodeSize=${decodePayload.size}")
            }
            val bmp: Bitmap? = try {
                if (payloadType == 100) {
                    EZMediaUtils.decodeH265FrameWithData(decodePayload)
                } else {
                    EZMediaUtils.decodeFrameWithData(decodePayload)
                }
            } catch (t: Throwable) {
                Log.w(TAG, "decode frame(type=$payloadType) threw", t); null
            }
            if (bmp != null) {
                framesDecoded++
                val flow = frameFlows.getOrPut(deviceSn) { MutableStateFlow<Bitmap?>(null) }
                flow.value = bmp
            } else {
                decodeNulls++
            }
            val now = System.currentTimeMillis()
            if (now - lastLogAt > 2000) {
                Log.i(TAG, "$deviceSn polled=$framesPolled decoded=$framesDecoded decode-null=$decodeNulls")
                lastLogAt = now
            }
        }
    }
}
