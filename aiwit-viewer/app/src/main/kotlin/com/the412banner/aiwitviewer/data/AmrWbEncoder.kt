package com.the412banner.aiwitviewer.data

import android.media.MediaCodec
import android.media.MediaFormat
import android.util.Log
import java.nio.ByteBuffer

/**
 * AMR-WB (16 kHz) encoder for camera talkback.
 *
 * The BT60 Plus `ciapp` build has only the AMR-WB decoder on the speaker
 * path (`Decoder_amr_*`), so G.711A is not usable.  Android's
 * `c2.android.amrwb.encoder` emits RFC 4867 octet-aligned frames with a TOC
 * byte, which match the camera's frame-size table.
 */
class AmrWbEncoder {
    private val codec: MediaCodec
    private val info = MediaCodec.BufferInfo()
    private var ptsUs = 0L
    private var reported = false

    init {
        codec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_AUDIO_AMR_WB)
        val fmt = MediaFormat.createAudioFormat(
            MediaFormat.MIMETYPE_AUDIO_AMR_WB, 16000, 1
        )
        fmt.setInteger(MediaFormat.KEY_BIT_RATE, 23850)
        fmt.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 640)
        codec.configure(fmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        codec.start()
        Log.i(TAG, "AMR-WB encoder started")
    }

    @Synchronized
    fun encode(pcm: ByteArray): List<ByteArray> {
        val out = ArrayList<ByteArray>(2)
        val inIdx = codec.dequeueInputBuffer(5_000)
        if (inIdx >= 0) {
            val buf: ByteBuffer = codec.getInputBuffer(inIdx) ?: return out
            buf.clear()
            buf.put(pcm, 0, pcm.size.coerceAtMost(buf.remaining()))
            codec.queueInputBuffer(inIdx, 0, pcm.size, ptsUs, 0)
            ptsUs += 20_000
        }
        while (true) {
            val idx = codec.dequeueOutputBuffer(info, 0)
            if (idx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                Log.i(TAG, "AMR-WB output format ${codec.outputFormat}")
                continue
            }
            if (idx < 0) break
            if (info.size > 0 && (info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG) == 0) {
                val bb = codec.getOutputBuffer(idx)
                if (bb != null) {
                    val frame = ByteArray(info.size)
                    bb.position(info.offset)
                    bb.get(frame)
                    if (!reported) {
                        reported = true
                        Log.i(TAG, "first AMR-WB frame len=${frame.size} " +
                            "hex=${frame.take(8).joinToString(" ") { "%02x".format(it) }}")
                    }
                    out.add(frame)
                }
            }
            codec.releaseOutputBuffer(idx, false)
        }
        return out
    }

    fun release() {
        try { codec.stop() } catch (_: Throwable) {}
        try { codec.release() } catch (_: Throwable) {}
    }

    companion object {
        private const val TAG = "AmrWbEncoder"
    }
}
