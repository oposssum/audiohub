package com.audiohub.listener

import com.audiohub.protocol.ProtocolConstants
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.abs
import kotlin.math.roundToInt

/** Preconfigured listener jitter-buffer latency profiles. */
enum class BufferProfile(
    val targetFrames: Int,
    val maxFrames: Int,
    val displayName: String,
) {
    LOW_LATENCY(targetFrames = 9, maxFrames = 27, displayName = "Low Latency (~45 ms)"),
    STABLE_WIFI(targetFrames = 20, maxFrames = 60, displayName = "Stable Wi-Fi (~100 ms)"),
}

/** Point-in-time diagnostic counters for the listener jitter buffer. */
data class JitterBufferStats(
    val bufferedFrames: Int,
    val targetFrames: Int,
    val maxFrames: Int,
    val ready: Boolean,
    val lostPackets: Long,
    val lateOrDuplicatePackets: Long,
    val overflowDrops: Long,
    val underruns: Long,
    val driftSamplesInserted: Long,
    val driftSamplesDropped: Long,
)

/**
 * Thread-safe bounded jitter buffer with pre-buffer gating, bounded packet-loss silence
 * concealment, uint32 sequence wraparound handling, and zero-crossing clock-drift compensation.
 */
class JitterBuffer(
    profile: BufferProfile = BufferProfile.STABLE_WIFI,
    targetFrames: Int = profile.targetFrames,
    maxFrames: Int = profile.maxFrames,
    private val maxLossConcealmentFrames: Int = 4,
    private val driftThresholdFrames: Double = 2.0,
    private val driftCooldownFrames: Int = 25,
) {
    private val lock = Any()
    private var activeProfile: BufferProfile = profile
    private var activeTargetFrames: Int = targetFrames
    private var activeMaxFrames: Int = maxFrames

    private val queue = ArrayDeque<ByteArray>()
    private var isReady: Boolean = false
    private var lastSequence: Long? = null
    private var emaDepth: Double = targetFrames.toDouble()
    private var framesSinceDriftAdjust: Int = 0

    private var lostPackets: Long = 0L
    private var lateOrDuplicate: Long = 0L
    private var overflowDrops: Long = 0L
    private var underruns: Long = 0L
    private var driftSamplesInserted: Long = 0L
    private var driftSamplesDropped: Long = 0L

    init {
        require(targetFrames >= 1 && maxFrames >= targetFrames) {
            "Require 1 <= targetFrames <= maxFrames"
        }
        require(maxLossConcealmentFrames >= 0) {
            "maxLossConcealmentFrames must be non-negative"
        }
        require(driftThresholdFrames > 0.0 && driftCooldownFrames >= 1) {
            "Invalid drift compensation thresholds"
        }
    }

    val profile: BufferProfile
        get() = synchronized(lock) { activeProfile }

    val targetFrames: Int
        get() = synchronized(lock) { activeTargetFrames }

    val maxFrames: Int
        get() = synchronized(lock) { activeMaxFrames }

    val ready: Boolean
        get() = synchronized(lock) { isReady }

    val bufferedFrames: Int
        get() = synchronized(lock) { queue.size }

    /**
     * Switches latency profile on the fly without resetting sequence tracking or disconnecting.
     * Lowering latency trims oldest queued frames down to the new target so delay drops immediately.
     */
    fun setProfile(profile: BufferProfile) {
        synchronized(lock) {
            val previousTarget = activeTargetFrames
            activeProfile = profile
            activeTargetFrames = profile.targetFrames
            activeMaxFrames = profile.maxFrames

            val trimLimit = if (activeTargetFrames < previousTarget) {
                activeTargetFrames
            } else {
                activeMaxFrames
            }
            while (queue.size > trimLimit) {
                queue.removeFirst()
                overflowDrops++
            }
            val depthCap = maxOf(queue.size, activeTargetFrames).toDouble()
            if (emaDepth > depthCap) {
                emaDepth = depthCap
            }
            if (!isReady && queue.size >= activeTargetFrames) {
                isReady = true
                emaDepth = queue.size.toDouble()
            }
        }
    }

    /** Clears queued audio frames and resets sequence tracking and counters. */
    fun reset() {
        synchronized(lock) {
            queue.clear()
            isReady = false
            lastSequence = null
            emaDepth = activeTargetFrames.toDouble()
            framesSinceDriftAdjust = 0
            lostPackets = 0L
            lateOrDuplicate = 0L
            overflowDrops = 0L
            underruns = 0L
            driftSamplesInserted = 0L
            driftSamplesDropped = 0L
        }
    }

    /**
     * Inserts an incoming PCM frame, concealing bounded sequence gaps with silence frames.
     *
     * Returns `true` if the frame was accepted, or `false` if it was a duplicate/late packet.
     */
    fun pushPacket(sequence: Long, payload: ByteArray): Boolean {
        require(sequence in 0L..ProtocolConstants.MAX_UINT32) {
            "Sequence number out of uint32 range: $sequence"
        }
        require(payload.isNotEmpty() && payload.size % ProtocolConstants.BYTES_PER_SAMPLE == 0) {
            "Payload must be non-empty and aligned to stereo sample width"
        }

        synchronized(lock) {
            val prevSeq = lastSequence
            if (prevSeq == null) {
                lastSequence = sequence
                appendBoundedLocked(payload.copyOf())
            } else {
                val delta = (((sequence - prevSeq) + 0x8000_0000L) and 0xFFFF_FFFFL) - 0x8000_0000L
                if (delta <= 0L) {
                    lateOrDuplicate++
                    return false
                }

                if (delta > 1L) {
                    val missing = delta - 1L
                    lostPackets += missing
                    val concealCount = minOf(missing, maxLossConcealmentFrames.toLong()).toInt()
                    val silence = ByteArray(payload.size)
                    repeat(concealCount) {
                        appendBoundedLocked(silence)
                    }
                }

                lastSequence = sequence
                appendBoundedLocked(payload.copyOf())
            }

            if (!isReady && queue.size >= activeTargetFrames) {
                isReady = true
                emaDepth = queue.size.toDouble()
            }

            return true
        }
    }

    /**
     * Pops the next PCM frame if the pre-buffer threshold has been met, applying single-sample
     * zero-crossing clock-drift compensation when sustained queue offset is detected.
     */
    fun popFrame(): ByteArray? {
        synchronized(lock) {
            if (!isReady) {
                return null
            }

            if (queue.isEmpty()) {
                isReady = false
                underruns++
                return null
            }

            val depthBeforePop = queue.size
            var frame = queue.removeFirst()

            emaDepth = 0.9 * emaDepth + 0.1 * depthBeforePop
            framesSinceDriftAdjust++

            if (framesSinceDriftAdjust >= driftCooldownFrames &&
                frame.size >= 2 * ProtocolConstants.BYTES_PER_SAMPLE
            ) {
                if (emaDepth >= activeTargetFrames + driftThresholdFrames) {
                    frame = dropOneStereoSampleZeroCrossing(frame)
                    driftSamplesDropped++
                    framesSinceDriftAdjust = 0
                } else if (emaDepth <= activeTargetFrames - driftThresholdFrames && queue.isNotEmpty()) {
                    frame = insertOneStereoSampleZeroCrossing(frame)
                    driftSamplesInserted++
                    framesSinceDriftAdjust = 0
                }
            }

            return frame
        }
    }

    /** Returns a thread-safe snapshot of jitter-buffer metrics. */
    fun stats(): JitterBufferStats = synchronized(lock) {
        JitterBufferStats(
            bufferedFrames = queue.size,
            targetFrames = activeTargetFrames,
            maxFrames = activeMaxFrames,
            ready = isReady,
            lostPackets = lostPackets,
            lateOrDuplicatePackets = lateOrDuplicate,
            overflowDrops = overflowDrops,
            underruns = underruns,
            driftSamplesInserted = driftSamplesInserted,
            driftSamplesDropped = driftSamplesDropped,
        )
    }

    private fun appendBoundedLocked(frame: ByteArray) {
        while (queue.size >= activeMaxFrames) {
            queue.removeFirst()
            overflowDrops++
        }
        queue.addLast(frame)
    }

    companion object {
        private const val MIN_GAIN = 0.0f
        private const val MAX_GAIN = 2.0f

        /**
         * Scales interleaved s16le PCM samples by [gain] (`0.0f .. 2.0f`) with int16 clamping.
         */
        fun applyVolumePcm16(pcmBytes: ByteArray, gain: Float): ByteArray {
            require(pcmBytes.size % ProtocolConstants.BYTES_PER_SAMPLE == 0) {
                "PCM buffer length must be divisible by ${ProtocolConstants.BYTES_PER_SAMPLE} bytes"
            }
            require(!gain.isNaN() && gain in MIN_GAIN..MAX_GAIN) {
                "Volume gain must be within $MIN_GAIN..$MAX_GAIN"
            }
            if (gain == 0.0f) {
                return ByteArray(pcmBytes.size)
            }
            if (gain == 1.0f) {
                return pcmBytes.copyOf()
            }

            val sampleCount = pcmBytes.size / 2
            val inBuf = ByteBuffer.wrap(pcmBytes).order(ByteOrder.LITTLE_ENDIAN)
            val outBytes = ByteArray(pcmBytes.size)
            val outBuf = ByteBuffer.wrap(outBytes).order(ByteOrder.LITTLE_ENDIAN)

            for (i in 0 until sampleCount) {
                val sample = inBuf.short.toInt()
                val scaled = (sample * gain).roundToInt().coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt())
                outBuf.putShort(scaled.toShort())
            }
            return outBytes
        }

        /** Removes a single 4-byte stereo sample near a zero-crossing to relieve buffer buildup. */
        fun dropOneStereoSampleZeroCrossing(pcmBytes: ByteArray): ByteArray {
            val bps = ProtocolConstants.BYTES_PER_SAMPLE
            if (pcmBytes.size < 2 * bps || pcmBytes.size % bps != 0) {
                return pcmBytes
            }
            val samples = decodeShortsLe(pcmBytes)
            val idx = findZeroCrossingStereoIndex(samples)
            val byteOffset = idx * bps
            val out = ByteArray(pcmBytes.size - bps)
            System.arraycopy(pcmBytes, 0, out, 0, byteOffset)
            System.arraycopy(pcmBytes, byteOffset + bps, out, byteOffset, pcmBytes.size - byteOffset - bps)
            return out
        }

        /** Duplicates a single 4-byte stereo sample near a zero-crossing to prevent buffer drain. */
        fun insertOneStereoSampleZeroCrossing(pcmBytes: ByteArray): ByteArray {
            val bps = ProtocolConstants.BYTES_PER_SAMPLE
            if (pcmBytes.size < bps || pcmBytes.size % bps != 0) {
                return pcmBytes
            }
            val samples = decodeShortsLe(pcmBytes)
            val idx = findZeroCrossingStereoIndex(samples)
            val byteOffset = idx * bps
            val out = ByteArray(pcmBytes.size + bps)
            System.arraycopy(pcmBytes, 0, out, 0, byteOffset + bps)
            System.arraycopy(pcmBytes, byteOffset, out, byteOffset + bps, bps)
            System.arraycopy(pcmBytes, byteOffset + bps, out, byteOffset + 2 * bps, pcmBytes.size - byteOffset - bps)
            return out
        }

        private fun decodeShortsLe(pcmBytes: ByteArray): ShortArray {
            val sb = ByteBuffer.wrap(pcmBytes).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
            val arr = ShortArray(sb.remaining())
            sb.get(arr)
            return arr
        }

        private fun findZeroCrossingStereoIndex(samples: ShortArray): Int {
            val numStereo = samples.size / 2
            if (numStereo <= 2) {
                return 0
            }

            val margin = minOf(16, numStereo / 4)
            val ranges = listOf(
                margin until maxOf(margin + 1, numStereo - margin - 1),
                0 until (numStereo - 1),
            )

            for (range in ranges) {
                var bestIdx = -1
                var bestEnergy = Int.MAX_VALUE
                for (idx in range) {
                    val base = idx * 2
                    val l0 = samples[base].toInt()
                    val r0 = samples[base + 1].toInt()
                    val l1 = samples[base + 2].toInt()
                    val r1 = samples[base + 3].toInt()
                    val leftCross = (l0 <= 0 && l1 >= 0) || (l0 >= 0 && l1 <= 0)
                    val rightCross = (r0 <= 0 && r1 >= 0) || (r0 >= 0 && r1 <= 0)
                    if (leftCross || rightCross) {
                        val energy = abs(l0) + abs(r0)
                        if (energy < bestEnergy) {
                            bestEnergy = energy
                            bestIdx = idx
                        }
                    }
                }
                if (bestIdx >= 0) {
                    return bestIdx
                }
            }

            var bestIdx = 0
            var bestEnergy = Int.MAX_VALUE
            for (idx in 0 until numStereo) {
                val base = idx * 2
                val energy = abs(samples[base].toInt()) + abs(samples[base + 1].toInt())
                if (energy < bestEnergy) {
                    bestEnergy = energy
                    bestIdx = idx
                }
            }
            return bestIdx
        }
    }
}