package com.the412banner.aiwitviewer.data

import android.graphics.Bitmap
import android.media.Image
import android.media.MediaCodec
import android.media.MediaFormat
import android.util.Log
import java.nio.ByteBuffer

/**
 * Persistent HEVC decoder for the live preview.
 *
 * The vendored `EZMediaUtils.decodeH265FrameWithData` opens a fresh FFmpeg
 * context for every call, so P-frames have no reference pictures and come back
 * as gray concealment frames.  MediaCodec keeps the decoder (and its reference
 * frames) alive across the whole stream, and accepts the Annex-B access units
 * assembled in [LiveSession].
 */
class HevcDecoder {
    private var codec: MediaCodec? = null
    private var configuredWidth = 0
    private var configuredHeight = 0
    private var outWidth = 0
    private var outHeight = 0
    private var frameIndex = 0L
    private val info = MediaCodec.BufferInfo()

    private fun ensure(width: Int, height: Int): MediaCodec {
        codec?.let { return it }
        val c = MediaCodec.createDecoderByType(MediaFormat.MIMETYPE_VIDEO_HEVC)
        val fmt = MediaFormat.createVideoFormat(
            MediaFormat.MIMETYPE_VIDEO_HEVC, width, height
        )
        c.configure(fmt, null, null, 0)
        c.start()
        codec = c
        configuredWidth = width
        configuredHeight = height
        Log.i(TAG, "MediaCodec HEVC decoder started ${width}x${height}")
        return c
    }

    @Synchronized
    fun decode(annexB: ByteArray, width: Int, height: Int): Bitmap? {
        if (annexB.isEmpty()) return null
        val c = try {
            ensure(width, height)
        } catch (t: Throwable) {
            Log.w(TAG, "cannot create HEVC decoder: ${t.message}", t)
            return null
        }
        try {
            var inIdx = c.dequeueInputBuffer(2_000)
            if (inIdx < 0) {
                // Buffer full: drain one picture first, then retry.
                drain(c)?.let { return it }
                inIdx = c.dequeueInputBuffer(2_000)
            }
            if (inIdx >= 0) {
                val buf: ByteBuffer = c.getInputBuffer(inIdx) ?: return null
                buf.clear()
                buf.put(annexB)
                c.queueInputBuffer(
                    inIdx, 0, annexB.size,
                    frameIndex++ * 33_333L, 0
                )
            }
            return drain(c)
        } catch (t: Throwable) {
            Log.w(TAG, "HEVC decode failed: ${t.message}", t)
            return null
        }
    }

    private fun drain(c: MediaCodec): Bitmap? {
        while (true) {
            val idx = c.dequeueOutputBuffer(info, 5_000)
            when {
                idx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> {
                    val f = c.outputFormat
                    outWidth = f.getInteger(MediaFormat.KEY_WIDTH)
                    outHeight = f.getInteger(MediaFormat.KEY_HEIGHT)
                    Log.i(TAG, "HEVC output format ${outWidth}x$outHeight")
                }
                idx >= 0 -> {
                    var bmp: Bitmap? = null
                    if (info.size > 0) {
                        val img = try {
                            c.getOutputImage(idx)
                        } catch (_: Throwable) {
                            null
                        }
                        if (img != null) {
                            bmp = try {
                                yuvToBitmap(img)
                            } finally {
                                img.close()
                            }
                        }
                    }
                    c.releaseOutputBuffer(idx, false)
                    if (bmp != null) return bmp
                    return null
                }
                idx == MediaCodec.INFO_TRY_AGAIN_LATER -> return null
                else -> return null
            }
        }
    }

    private fun yuvToBitmap(image: Image): Bitmap {
        val w = image.width
        val h = image.height
        val yPlane = image.planes[0]
        val uPlane = image.planes[1]
        val vPlane = image.planes[2]
        val yBuf = yPlane.buffer
        val uBuf = uPlane.buffer
        val vBuf = vPlane.buffer
        val yArr = ByteArray(yBuf.remaining()).also { yBuf.get(it) }
        val uArr = ByteArray(uBuf.remaining()).also { uBuf.get(it) }
        val vArr = ByteArray(vBuf.remaining()).also { vBuf.get(it) }
        val yStride = yPlane.rowStride
        val uvStride = uPlane.rowStride
        val yStep = yPlane.pixelStride
        val uStep = uPlane.pixelStride
        val vStep = vPlane.pixelStride

        val out = IntArray(w * h)
        var o = 0
        for (j in 0 until h) {
            val yRow = j * yStride
            val uvRow = (j shr 1) * uvStride
            for (i in 0 until w) {
                val y = yArr[yRow + i * yStep].toInt() and 0xff
                val u = (uArr[uvRow + (i shr 1) * uStep].toInt() and 0xff) - 128
                val v = (vArr[uvRow + (i shr 1) * vStep].toInt() and 0xff) - 128
                val yy = (y - 16).coerceAtLeast(0) * 298
                val r = (yy + 459 * v) shr 8
                val g = (yy - 55 * u - 136 * v) shr 8
                val b = (yy + 541 * u) shr 8
                out[o++] = (0xff shl 24) or
                    ((r.coerceIn(0, 255)) shl 16) or
                    ((g.coerceIn(0, 255)) shl 8) or
                    b.coerceIn(0, 255)
            }
        }
        return Bitmap.createBitmap(out, w, h, Bitmap.Config.ARGB_8888)
    }

    @Synchronized
    fun release() {
        try {
            codec?.stop()
        } catch (_: Throwable) {
        }
        try {
            codec?.release()
        } catch (_: Throwable) {
        }
        codec = null
    }

    companion object {
        private const val TAG = "HevcDecoder"
    }
}
