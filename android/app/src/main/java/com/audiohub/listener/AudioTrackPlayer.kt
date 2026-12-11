package com.audiohub.listener

import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioTrack
import com.audiohub.logging.AppLog
import com.audiohub.protocol.ProtocolConstants
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Low-latency `AudioTrack` playback worker consuming 5 ms stereo `s16le` PCM frames from
 * [JitterBuffer] on a dedicated audio thread (`48 kHz`, `CHANNEL_OUT_STEREO`, `USAGE_MEDIA`).
 */
class AudioTrackPlayer(
    private val jitterBuffer: JitterBuffer,
    initialVolume: Float = 1.0f,
) {
    companion object {
        private const val TAG = "AudioTrackPlayer"
        private const val IDLE_POLL_SLEEP_MS = 2L
    }

    private val running = AtomicBoolean(false)

    @Volatile
    private var volumeGain: Float = initialVolume.coerceIn(0.0f, 2.0f)

    @Volatile
    private var audioTrack: AudioTrack? = null

    private var playbackThread: Thread? = null

    val isPlaying: Boolean
        get() = running.get()

    var volume: Float
        get() = volumeGain
        set(value) {
            volumeGain = value.coerceIn(0.0f, 2.0f)
        }

    /**
     * Initializes `AudioTrack` (`48 kHz`, stereo, `PCM_16BIT`, `MODE_STREAM`) and starts the
     * dedicated playback thread.
     */
    fun start() {
        if (!running.compareAndSet(false, true)) {
            return
        }

        try {
            val minBufferBytes = AudioTrack.getMinBufferSize(
                ProtocolConstants.SAMPLE_RATE,
                AudioFormat.CHANNEL_OUT_STEREO,
                AudioFormat.ENCODING_PCM_16BIT,
            ).coerceAtLeast(ProtocolConstants.PAYLOAD_BYTES * 4)

            val attributes = AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_MEDIA)
                .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                .build()

            val format = AudioFormat.Builder()
                .setSampleRate(ProtocolConstants.SAMPLE_RATE)
                .setChannelMask(AudioFormat.CHANNEL_OUT_STEREO)
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .build()

            val track = AudioTrack.Builder()
                .setAudioAttributes(attributes)
                .setAudioFormat(format)
                .setTransferMode(AudioTrack.MODE_STREAM)
                .setBufferSizeInBytes(minBufferBytes)
                .build()

            if (track.state != AudioTrack.STATE_INITIALIZED) {
                track.release()
                throw IllegalStateException("AudioTrack failed to initialize")
            }

            track.play()
            audioTrack = track

            playbackThread = Thread({ runPlaybackLoop(track) }, "audiohub-audiotrack-play").apply {
                priority = Thread.MAX_PRIORITY
                isDaemon = true
                start()
            }
            AppLog.i(TAG, "AudioTrack started (48 kHz stereo PCM_16BIT, buffer=$minBufferBytes B)")
        } catch (t: Throwable) {
            running.set(false)
            val track = audioTrack
            audioTrack = null
            runCatching { track?.release() }
            AppLog.e(TAG, "Failed to start AudioTrackPlayer", t)
            throw t
        }
    }

    /** Stops playback, joins the audio thread, and releases the `AudioTrack` instance. */
    fun stop() {
        running.set(false)
        val thread = playbackThread
        playbackThread = null
        if (thread != null && thread !== Thread.currentThread()) {
            runCatching { thread.join(1_000L) }
        }

        val track = audioTrack
        audioTrack = null
        if (track != null) {
            runCatching {
                if (track.playState == AudioTrack.PLAYSTATE_PLAYING) {
                    track.pause()
                    track.flush()
                }
                track.stop()
            }
            runCatching { track.release() }
        }
        AppLog.i(TAG, "AudioTrack stopped")
    }

    private fun runPlaybackLoop(track: AudioTrack) {
        while (running.get() && !Thread.currentThread().isInterrupted) {
            val rawFrame = jitterBuffer.popFrame()
            if (rawFrame == null) {
                try {
                    Thread.sleep(IDLE_POLL_SLEEP_MS)
                } catch (_: InterruptedException) {
                    break
                }
                continue
            }

            val scaledFrame = JitterBuffer.applyVolumePcm16(rawFrame, volumeGain)
            var offset = 0
            while (offset < scaledFrame.size && running.get()) {
                val written = track.write(
                    scaledFrame,
                    offset,
                    scaledFrame.size - offset,
                    AudioTrack.WRITE_BLOCKING,
                )
                if (written > 0) {
                    offset += written
                } else if (written < 0) {
                    AppLog.e(TAG, "AudioTrack.write failed with code $written")
                    running.set(false)
                    break
                }
            }
        }
    }
}