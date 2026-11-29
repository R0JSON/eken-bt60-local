package com.the412banner.aiwitviewer.data

import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioTrack
import android.media.MediaCodec
import android.media.MediaFormat
import android.util.Log
import java.nio.ByteBuffer
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Plays the camera's live audio.
 *
 * The camera sends one AAC-LC ADTS frame per RTP payload type 97 (16 kHz,
 * mono, 1024 samples = 64 ms).  MediaCodec wants raw AAC plus an
 * AudioSpecificConfig, so the ADTS header is parsed and stripped here.
 */
class AacAudioPlayer(private val dumpFile: java.io.File? = null) {
    private val running = AtomicBoolean(false)
    private val queue = LinkedBlockingQueue<ByteArray>(48)
    private var dumpStream: java.io.FileOutputStream? = null
    private var dumpBytes = 0L
    private var thread: Thread? = null
    private var codec: MediaCodec? = null
    private var track: AudioTrack? = null
    private var sampleRate = 16000
    private var channels = 1
    private var csd: ByteArray? = null
    private var submitted = 0L
    private var decoded = 0L
    private var writtenBytes = 0L
    private var lastLog = 0L
    private var nonZeroReported = false

    fun submit(adts: ByteArray) {
        if (adts.size < 7) return
        if ((adts[0].toInt() and 0xff) != 0xff || (adts[1].toInt() and 0xf0) != 0xf0) {
            if (submitted < 3) Log.w(TAG, "not ADTS: ${adts.take(4).joinToString(" ") { "%02x".format(it) }}")
            return
        }
        parseHeader(adts)
        if (!running.get()) start()
        if (queue.size >= 44) queue.poll()
        queue.offer(adts)
        submitted++
        val now = System.currentTimeMillis()
        if (now - lastLog > 5000) {
            lastLog = now
            Log.i(TAG, "audio submitted=$submitted decoded=$decoded bytes=$writtenBytes queue=${queue.size} rate=$sampleRate ch=$channels")
        }
    }

    private fun parseHeader(adts: ByteArray) {
        if (csd != null) return
        val profile = (adts[2].toInt() ushr 6) and 0x03      // 1 = AAC LC
        val freqIdx = (adts[2].toInt() ushr 2) and 0x0f
        val chanCfg = ((adts[2].toInt() and 0x01) shl 2) or
            ((adts[3].toInt() ushr 6) and 0x03)
        sampleRate = when (freqIdx) {
            0 -> 96000; 1 -> 88200; 2 -> 64000; 3 -> 48000
            4 -> 44100; 5 -> 32000; 6 -> 24000; 7 -> 22050
            8 -> 16000; 9 -> 12000; 10 -> 11025; 11 -> 8000
            else -> 16000
        }
        channels = if (chanCfg == 0) 2 else chanCfg
        val objectType = profile + 1
        csd = byteArrayOf(
            ((objectType shl 3) or (freqIdx ushr 1)).toByte(),
            (((freqIdx and 1) shl 7) or (chanCfg shl 3)).toByte(),
        )
        Log.i(TAG, "AAC csd profile=$profile freqIdx=$freqIdx rate=$sampleRate ch=$chanCfg")
    }

    private fun start() {
        if (!running.compareAndSet(false, true)) return
        thread = Thread({ runLoop() }, "AacAudioPlayer").also { it.start() }
    }

    private fun runLoop() {
        try {
            val c = MediaCodec.createDecoderByType(MediaFormat.MIMETYPE_AUDIO_AAC)
            val fmt = MediaFormat.createAudioFormat(
                MediaFormat.MIMETYPE_AUDIO_AAC, sampleRate, channels
            )
            csd?.let { fmt.setByteBuffer("csd-0", ByteBuffer.wrap(it)) }
            c.configure(fmt, null, null, 0)
            c.start()
            codec = c

            val minBuf = AudioTrack.getMinBufferSize(
                sampleRate, AudioFormat.CHANNEL_OUT_MONO,
                AudioFormat.ENCODING_PCM_16BIT
            ).coerceAtLeast(4096)
            val at = AudioTrack.Builder()
                .setAudioAttributes(
                    AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_MEDIA)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                        .build()
                )
                .setAudioFormat(
                    AudioFormat.Builder()
                        .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                        .setSampleRate(sampleRate)
                        .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                        .build()
                )
                .setBufferSizeInBytes(minBuf * 2)
                .setTransferMode(AudioTrack.MODE_STREAM)
                .build()
            at.play()
            track = at
            Log.i(TAG, "AudioTrack started ${sampleRate}Hz mono buffer=$minBuf")

            val info = MediaCodec.BufferInfo()
            var pts = 0L
            while (running.get()) {
                val adts = queue.poll(20, java.util.concurrent.TimeUnit.MILLISECONDS)
                if (adts != null) {
                    val protectionAbsent = adts[1].toInt() and 1
                    val header = if (protectionAbsent == 1) 7 else 9
                    val frameLen = ((adts[3].toInt() and 0x03) shl 11) or
                        ((adts[4].toInt() and 0xff) shl 3) or
                        ((adts[5].toInt() and 0xff) ushr 5)
                    val end = frameLen.coerceIn(header, adts.size)
                    val inIdx = c.dequeueInputBuffer(10_000)
                    if (inIdx >= 0) {
                        val buf = c.getInputBuffer(inIdx)!!
                        buf.clear()
                        buf.put(adts, header, end - header)
                        c.queueInputBuffer(inIdx, 0, end - header, pts, 0)
                        pts += 64_000
                    }
                }
                var outIdx = c.dequeueOutputBuffer(info, 5_000)
                if (outIdx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                    val out = c.outputFormat
                    sampleRate = out.getInteger(MediaFormat.KEY_SAMPLE_RATE)
                    channels = out.getInteger(MediaFormat.KEY_CHANNEL_COUNT)
                    Log.i(TAG, "AAC output ${sampleRate}Hz ch=$channels")
                }
                while (outIdx >= 0) {
                    val bb = c.getOutputBuffer(outIdx)
                    if (bb != null && info.size > 0) {
                        val pcm = ByteArray(info.size)
                        bb.position(info.offset)
                        bb.get(pcm)
                        track?.write(pcm, 0, pcm.size)
                        if (dumpFile != null && dumpBytes < 640_000L) {
                            try {
                                if (dumpStream == null) {
                                    dumpStream = java.io.FileOutputStream(dumpFile)
                                    Log.i(TAG, "dumping camera PCM to ${dumpFile.absolutePath}")
                                }
                                dumpStream?.write(pcm)
                                dumpBytes += pcm.size
                                if (dumpBytes >= 640_000L) {
                                    dumpStream?.close()
                                    dumpStream = null
                                    Log.i(TAG, "PCM dump complete ($dumpBytes bytes)")
                                }
                            } catch (t: Throwable) {
                                Log.w(TAG, "PCM dump failed: ${t.message}")
                                dumpStream = null
                            }
                        }
                        writtenBytes += pcm.size
                        decoded++
                        if (!nonZeroReported) {
                            for (b in pcm) {
                                if (b.toInt() != 0) {
                                    nonZeroReported = true
                                    Log.i(TAG, "first non-zero PCM sample after $decoded frames")
                                    break
                                }
                            }
                        }
                    }
                    c.releaseOutputBuffer(outIdx, false)
                    outIdx = c.dequeueOutputBuffer(info, 0)
                }
            }
        } catch (t: Throwable) {
            Log.w(TAG, "AAC player failed: ${t.message}", t)
        } finally {
            try { dumpStream?.close() } catch (_: Throwable) {}
            dumpStream = null
            try { track?.stop() } catch (_: Throwable) {}
            try { track?.release() } catch (_: Throwable) {}
            track = null
            try { codec?.stop() } catch (_: Throwable) {}
            try { codec?.release() } catch (_: Throwable) {}
            codec = null
            running.set(false)
            Log.i(TAG, "AAC player stopped submitted=$submitted decoded=$decoded bytes=$writtenBytes")
        }
    }

    fun release() {
        running.set(false)
        thread?.interrupt()
        thread = null
        queue.clear()
    }

    companion object {
        private const val TAG = "AacAudioPlayer"
    }
}
