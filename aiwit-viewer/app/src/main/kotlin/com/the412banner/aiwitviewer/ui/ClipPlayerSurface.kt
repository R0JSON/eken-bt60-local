package com.the412banner.aiwitviewer.ui

import android.media.MediaPlayer
import android.util.Log
import android.view.SurfaceHolder
import android.view.SurfaceView
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.Pause
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material.icons.filled.Replay
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import com.the412banner.aiwitviewer.BuildConfig
import com.the412banner.aiwitviewer.data.InsecureTls
import com.the412banner.aiwitviewer.data.Recording
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.withContext
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import javax.net.ssl.HttpsURLConnection

private const val TAG = "ClipPlayerSurface"

/**
 * Inline recording player.
 *
 * The backend serves recordings as **MP4** (H.264/AAC) over
 * `http://<host>:8000/media/...`; the vendor `EZCloudStoragePlayer` only
 * understands the camera's proprietary `.ts2` format, so it cannot play them.
 *
 * The conversion does not put the MP4 `moov` atom first, and Android's HTTP
 * `MediaPlayer` handles that poorly (`MediaPlayer -38/0`).  The clip is
 * therefore downloaded once into the app cache and played from disk; the
 * local `MediaPlayer` reads the MP4 normally.
 */
@Composable
fun ClipPlayerSurface(
    clip: Recording,
    cacheDirPath: String,
    signedUrlProvider: suspend (Recording) -> String,
    onClose: () -> Unit,
    modifier: Modifier = Modifier,
) {
    var mediaPlayer by remember(clip.fileName) { mutableStateOf<MediaPlayer?>(null) }
    var localPath by remember(clip.fileName) { mutableStateOf<String?>(null) }
    var isPaused by remember(clip.fileName) { mutableStateOf(false) }
    var statusText by remember(clip.fileName) { mutableStateOf("Preparing…") }
    var errorText by remember(clip.fileName) { mutableStateOf<String?>(null) }
    var downloadProgress by remember(clip.fileName) { mutableFloatStateOf(0f) }
    var videoWidth by remember(clip.fileName) { mutableIntStateOf(0) }
    var videoHeight by remember(clip.fileName) { mutableIntStateOf(0) }
    var positionSec by remember(clip.fileName) { mutableFloatStateOf(0f) }
    var totalDurationSec by remember(clip.fileName) {
        mutableFloatStateOf(clip.duration / 1000f)
    }
    var sliderDragging by remember(clip.fileName) { mutableStateOf(false) }
    var sliderValue by remember(clip.fileName) { mutableFloatStateOf(0f) }

    LaunchedEffect(clip.fileName) {
        try {
            val local = File(cacheDirPath, clip.fileName.replace('/', '_'))
            val expected = clip.length
            if (local.exists() && (expected <= 0 || local.length() == expected)) {
                localPath = local.absolutePath
                statusText = "Preparing…"
                return@LaunchedEffect
            }

            local.parentFile?.mkdirs()
            val url = signedUrlProvider(clip)
            val tmp = File(local.parentFile, local.name + ".part")
            if (tmp.exists()) tmp.delete()
            downloadToFile(url, tmp) { p ->
                downloadProgress = p
                statusText = "Downloading ${(p * 100).toInt()}%"
            }
            if (local.exists()) local.delete()
            if (!tmp.renameTo(local)) {
                tmp.copyTo(local, overwrite = true)
                tmp.delete()
            }
            downloadProgress = 1f
            localPath = local.absolutePath
            statusText = "Preparing…"
        } catch (t: Throwable) {
            Log.e(TAG, "clip download failed", t)
            errorText = "Download: ${t.message ?: t.javaClass.simpleName}"
            statusText = "Error"
        }
    }

    DisposableEffect(clip.fileName) {
        onDispose {
            try { mediaPlayer?.release() } catch (_: Throwable) {}
            mediaPlayer = null
        }
    }

    LaunchedEffect(mediaPlayer) {
        while (isActive) {
            val mp = mediaPlayer
            if (mp != null) {
                try {
                    if (!sliderDragging) {
                        positionSec = mp.currentPosition / 1000f
                        sliderValue = positionSec
                    }
                    val d = mp.duration
                    if (d > 0) totalDurationSec = d / 1000f
                } catch (_: IllegalStateException) {
                    // Not prepared yet or already released.
                }
            }
            delay(250)
        }
    }

    val videoAspect = if (videoWidth > 0 && videoHeight > 0) {
        videoWidth.toFloat() / videoHeight.toFloat()
    } else {
        16f / 9f
    }

    Column(modifier = modifier) {
        Box(
            modifier = Modifier
                .fillMaxWidth()
                .aspectRatio(videoAspect)
                .clip(RoundedCornerShape(8.dp))
                .background(Color.Black),
            contentAlignment = Alignment.Center,
        ) {
            when {
                errorText != null -> {
                    Text(
                        "Error: $errorText",
                        color = MaterialTheme.colorScheme.error,
                        modifier = Modifier.padding(16.dp),
                    )
                }
                localPath == null -> {
                    Column(horizontalAlignment = Alignment.CenterHorizontally) {
                        CircularProgressIndicator()
                        if (downloadProgress > 0f) {
                            Spacer(Modifier.height(8.dp))
                            Text("${(downloadProgress * 100).toInt()}%", color = Color.White)
                        }
                    }
                }
                else -> {
                    key(localPath, clip.fileName) {
                        AndroidView(
                            modifier = Modifier.fillMaxSize(),
                            factory = { ctx ->
                                SurfaceView(ctx).also { sv ->
                                    sv.holder.addCallback(object : SurfaceHolder.Callback {
                                        override fun surfaceCreated(holder: SurfaceHolder) {
                                            val mediaPath = localPath ?: return
                                            val mp = MediaPlayer()
                                            try {
                                                mp.setDataSource(mediaPath)
                                                mp.setSurface(holder.surface)
                                                mp.setOnVideoSizeChangedListener { _, w, h ->
                                                    videoWidth = w
                                                    videoHeight = h
                                                    statusText = "${w}×${h}"
                                                }
                                                mp.setOnPreparedListener { p ->
                                                    totalDurationSec = p.duration / 1000f
                                                    p.start()
                                                    isPaused = false
                                                    statusText = "Playing"
                                                    Log.i(TAG, "MediaPlayer prepared ${p.duration} ms")
                                                }
                                                mp.setOnCompletionListener {
                                                    statusText = "Complete"
                                                    positionSec = totalDurationSec
                                                }
                                                mp.setOnErrorListener { _, what, extra ->
                                                    Log.e(TAG, "MediaPlayer error $what/$extra")
                                                    errorText = "MediaPlayer $what/$extra"
                                                    statusText = "Error"
                                                    true
                                                }
                                                mp.setOnBufferingUpdateListener { _, percent ->
                                                    if (percent in 0..99) {
                                                        statusText = "Buffering $percent%"
                                                    }
                                                }
                                                mp.setOnInfoListener { _, what, _ ->
                                                    if (what == MediaPlayer.MEDIA_INFO_VIDEO_RENDERING_START) {
                                                        statusText = "Playing"
                                                    }
                                                    false
                                                }
                                                mp.prepareAsync()
                                                mediaPlayer = mp
                                            } catch (t: Throwable) {
                                                Log.e(TAG, "prepare failed", t)
                                                errorText = "Playback: ${t.message ?: t.javaClass.simpleName}"
                                                statusText = "Error"
                                                try { mp.release() } catch (_: Throwable) {}
                                            }
                                        }

                                        override fun surfaceChanged(
                                            holder: SurfaceHolder,
                                            format: Int,
                                            width: Int,
                                            height: Int,
                                        ) {
                                        }

                                        override fun surfaceDestroyed(holder: SurfaceHolder) {
                                            try { mediaPlayer?.release() } catch (_: Throwable) {}
                                            mediaPlayer = null
                                        }
                                    })
                                }
                            },
                        )
                    }
                }
            }
            IconButton(
                onClick = onClose,
                modifier = Modifier.align(Alignment.TopEnd).padding(4.dp),
            ) {
                Icon(
                    Icons.Filled.Close,
                    contentDescription = "Close player",
                    tint = Color.White.copy(alpha = 0.85f),
                )
            }
            Text(
                "MP4 / H.264",
                style = MaterialTheme.typography.labelSmall,
                color = Color.White.copy(alpha = 0.55f),
                modifier = Modifier
                    .align(Alignment.BottomStart)
                    .padding(6.dp),
            )
        }

        Row(
            modifier = Modifier.fillMaxWidth().padding(top = 6.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            IconButton(
                onClick = {
                    val mp = mediaPlayer ?: return@IconButton
                    try {
                        if (mp.isPlaying) {
                            mp.pause()
                            isPaused = true
                            statusText = "Paused"
                        } else {
                            mp.start()
                            isPaused = false
                            statusText = "Playing"
                        }
                    } catch (_: IllegalStateException) {
                    }
                },
                modifier = Modifier.size(36.dp),
            ) {
                Icon(
                    if (isPaused) Icons.Filled.PlayArrow else Icons.Filled.Pause,
                    contentDescription = if (isPaused) "Resume" else "Pause",
                )
            }
            IconButton(
                onClick = {
                    val mp = mediaPlayer ?: return@IconButton
                    try {
                        mp.seekTo(0)
                        if (!mp.isPlaying) mp.start()
                        positionSec = 0f
                        sliderValue = 0f
                        statusText = "Playing"
                    } catch (_: IllegalStateException) {
                    }
                },
                modifier = Modifier.size(36.dp),
            ) {
                Icon(Icons.Filled.Replay, contentDescription = "Restart from beginning")
            }
            Spacer(Modifier.width(4.dp))
            Text(
                fmtTime(if (sliderDragging) sliderValue else positionSec),
                style = MaterialTheme.typography.labelSmall,
                modifier = Modifier.widthIn(min = 36.dp),
            )
            Slider(
                value = (if (sliderDragging) sliderValue else positionSec)
                    .coerceIn(0f, totalDurationSec.coerceAtLeast(0.001f)),
                onValueChange = {
                    sliderDragging = true
                    sliderValue = it
                },
                onValueChangeFinished = {
                    sliderDragging = false
                    try {
                        mediaPlayer?.seekTo((sliderValue * 1000f).toInt())
                    } catch (_: IllegalStateException) {
                    }
                },
                valueRange = 0f..totalDurationSec.coerceAtLeast(0.001f),
                modifier = Modifier.weight(1f).padding(horizontal = 6.dp),
            )
            Text(
                fmtTime(totalDurationSec),
                style = MaterialTheme.typography.labelSmall,
                modifier = Modifier.widthIn(min = 36.dp),
            )
        }
        if (downloadProgress > 0f && downloadProgress < 1f) {
            LinearProgressIndicator(
                progress = { downloadProgress },
                modifier = Modifier.fillMaxWidth().padding(top = 2.dp),
            )
        }
        Text(
            statusText,
            style = MaterialTheme.typography.labelSmall,
            color = MaterialTheme.colorScheme.onSurface.copy(alpha = 0.6f),
            modifier = Modifier.padding(start = 8.dp, top = 2.dp),
        )
    }
}

private suspend fun downloadToFile(
    url: String,
    dest: File,
    onProgress: (Float) -> Unit,
) = withContext(Dispatchers.IO) {
    val connection = URL(url).openConnection() as HttpURLConnection
    if (connection is HttpsURLConnection && BuildConfig.AIWIT_INSECURE_TLS) {
        connection.sslSocketFactory = InsecureTls.socketFactory
        connection.hostnameVerifier = InsecureTls.hostnameVerifier
    }
    connection.connectTimeout = 15_000
    connection.readTimeout = 30_000
    connection.requestMethod = "GET"
    try {
        if (connection.responseCode !in 200..299) {
            throw IOException("HTTP ${connection.responseCode}")
        }
        val total = connection.contentLengthLong
        connection.inputStream.use { input ->
            dest.outputStream().use { out ->
                val buf = ByteArray(64 * 1024)
                var read = 0L
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    out.write(buf, 0, n)
                    read += n
                    if (total > 0) {
                        onProgress((read.toFloat() / total.toFloat()).coerceIn(0f, 1f))
                    }
                }
            }
        }
    } finally {
        connection.disconnect()
    }
}

private fun fmtTime(sec: Float): String {
    val s = sec.coerceAtLeast(0f).toInt()
    return "%d:%02d".format(s / 60, s % 60)
}
