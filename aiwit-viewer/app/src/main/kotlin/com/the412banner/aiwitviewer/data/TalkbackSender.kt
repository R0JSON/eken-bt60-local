package com.the412banner.aiwitviewer.data

import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.util.Log
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.util.Random
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Push-to-talk sender.
 *
 * The BT60 Plus camera decodes **AMR-WB** on its speaker path (`ciapp`
 * `thread_rtp_recv_main` -> `amr_decode`); it has no G.711 decoder.  Each RTP
 * packet carries one RFC 4867 octet-aligned AMR-WB frame:
 *
 *   12-byte RTP header, byte1 = 0xE2 (M=1, PT=98)
 *   sequence: big-endian 16-bit
 *   timestamp: 16 kHz sample counter
 *   SSRC: random
 *   payload: [TOC][speech bits], 18/24/33/37/41/47/51/59/61 bytes, PLAINTEXT
 *
 * The packet goes to the relay's speak port; the relay forwards it to the
 * camera's control socket.  [testTone] bypasses AudioRecord and emits a
 * 1 kHz tone for checking the camera speaker without a microphone.
 */
class TalkbackSender(
    private val host: String,
    private val port: Int,
    private val testTone: Boolean = false,
) {
    private val running = AtomicBoolean(false)
    private var thread: Thread? = null
    private var socket: DatagramSocket? = null
    private var encoder = AmrWbEncoder()
    private var seq = 0
    private var ts = 0
    private val ssrc = Random().nextInt()
    private var sent = 0L
    private var bytes = 0L
    private var lastLog = 0L
    private var firstFrames = 0

    val isRunning: Boolean get() = running.get()

    fun start() {
        if (!running.compareAndSet(false, true)) return
        thread = Thread({ loop() }, "TalkbackSender").also { it.start() }
    }

    fun stop() {
        running.set(false)
        try { socket?.close() } catch (_: Throwable) {}
        thread?.interrupt()
        thread = null
    }

    private fun loop() {
        var record: AudioRecord? = null
        try {
            val sock = DatagramSocket()
            socket = sock
            val addr = InetAddress.getByName(host)
            if (testTone) {
                runTone(sock, addr)
                return
            }

            val rate = 16000
            val min = AudioRecord.getMinBufferSize(
                rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
            ).coerceAtLeast(8192)
            val rec = try {
                AudioRecord(
                    MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                    rate, AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT, min
                )
            } catch (t: Throwable) {
                Log.w(TAG, "VOICE_COMMUNICATION failed, using MIC: ${t.message}")
                AudioRecord(
                    MediaRecorder.AudioSource.MIC,
                    rate, AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT, min
                )
            }
            record = rec
            if (rec.state != AudioRecord.STATE_INITIALIZED) {
                Log.w(TAG, "AudioRecord not initialized (state=${rec.state})")
                return
            }
            rec.startRecording()
            Log.i(TAG, "talkback started -> $host:$port (${rec.sampleRate}Hz, AMR-WB)")

            // 640 bytes = 320 samples = 20 ms at 16 kHz (one AMR-WB frame).
            val pcm = ByteArray(640)
            while (running.get()) {
                val n = rec.read(pcm, 0, pcm.size)
                if (n <= 0) continue
                sendPcm(if (n == pcm.size) pcm else pcm.copyOf(n), sock, addr)
            }
        } catch (t: Throwable) {
            if (running.get()) Log.w(TAG, "talkback failed: ${t.message}", t)
        } finally {
            try { record?.stop() } catch (_: Throwable) {}
            try { record?.release() } catch (_: Throwable) {}
            try { encoder.release() } catch (_: Throwable) {}
            try { socket?.close() } catch (_: Throwable) {}
            socket = null
            running.set(false)
            Log.i(TAG, "talkback stopped sent=$sent bytes=$bytes")
        }
    }

    private fun runTone(sock: DatagramSocket, addr: InetAddress) {
        Log.i(TAG, "talkback TEST TONE 1 kHz -> $host:$port (AMR-WB)")
        val pcm = ByteArray(640) // 320 samples = 20 ms
        var phase = 0.0
        var loggedPcm = false
        while (running.get()) {
            for (i in 0 until 320) {
                val v = (Math.sin(phase) * 12000).toInt()
                pcm[i * 2] = (v and 0xff).toByte()
                pcm[i * 2 + 1] = ((v shr 8) and 0xff).toByte()
                phase += 2.0 * Math.PI * 1000.0 / 16000.0
                if (phase > 2.0 * Math.PI) phase -= 2.0 * Math.PI
            }
            if (!loggedPcm) {
                loggedPcm = true
                var sum = 0.0
                var mn = 0
                var mx = 0
                var i = 0
                while (i < pcm.size) {
                    val v = ((pcm[i].toInt() and 0xff) or (pcm[i + 1].toInt() shl 8)).toShort().toInt()
                    if (v < mn) mn = v
                    if (v > mx) mx = v
                    sum += v.toDouble() * v
                    i += 2
                }
                Log.i(TAG, "tone pcm min=$mn max=$mx rms=${Math.sqrt(sum / 320)}")
            }
            sendPcm(pcm, sock, addr)
            Thread.sleep(20)
        }
    }

    private fun sendPcm(pcm: ByteArray, sock: DatagramSocket, addr: InetAddress) {
        val frames = encoder.encode(pcm)
        for (frame in frames) {
            // Some encoders prepend a CMR byte (RFC 4867 bandwidth-efficient);
            // the camera expects the TOC first.
            val payload = if (frame.size >= 2 && (frame[0].toInt() and 0xff) == 0xF0) {
                frame.copyOfRange(1, frame.size)
            } else {
                frame
            }
            if (payload.size !in AMR_WB_FRAME_SIZES) {
                if (firstFrames < 4) {
                    firstFrames++
                    Log.w(TAG, "skip AMR-WB frame len=${payload.size} " +
                        "hex=${payload.take(6).joinToString(" ") { "%02x".format(it) }}")
                }
                continue
            }
            val pkt = ByteArray(12 + payload.size)
            pkt[0] = 0x80.toByte()
            pkt[1] = 0xE2.toByte() // marker=1, PT=98 (AMR-WB)
            pkt[2] = ((seq ushr 8) and 0xff).toByte()
            pkt[3] = (seq and 0xff).toByte()
            pkt[4] = ((ts ushr 24) and 0xff).toByte()
            pkt[5] = ((ts ushr 16) and 0xff).toByte()
            pkt[6] = ((ts ushr 8) and 0xff).toByte()
            pkt[7] = (ts and 0xff).toByte()
            pkt[8] = ((ssrc ushr 24) and 0xff).toByte()
            pkt[9] = ((ssrc ushr 16) and 0xff).toByte()
            pkt[10] = ((ssrc ushr 8) and 0xff).toByte()
            pkt[11] = (ssrc and 0xff).toByte()
            System.arraycopy(payload, 0, pkt, 12, payload.size)
            sock.send(DatagramPacket(pkt, pkt.size, addr, port))
            seq = (seq + 1) and 0xffff
            ts += 320 // 20 ms at 16 kHz
            sent++
            bytes += pkt.size
        }
        val now = System.currentTimeMillis()
        if (now - lastLog > 3000) {
            lastLog = now
            Log.i(TAG, "talkback sent=$sent packets bytes=$bytes")
        }
    }

    companion object {
        private const val TAG = "TalkbackSender"
        private val AMR_WB_FRAME_SIZES = setOf(18, 24, 33, 37, 41, 47, 51, 59, 61)
    }
}
