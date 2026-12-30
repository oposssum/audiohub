package com.audiohub.listener

import com.audiohub.protocol.ProtocolConstants
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.PI
import kotlin.math.abs
import kotlin.math.roundToInt
import kotlin.math.sin

class JitterBufferTest {

    private fun makeSineFrame(phaseOffset: Int = 0, amplitude: Int = 12_000): ByteArray {
        val buf = ByteBuffer.allocate(ProtocolConstants.PAYLOAD_BYTES).order(ByteOrder.LITTLE_ENDIAN)
        for (i in 0 until ProtocolConstants.SAMPLES_PER_FRAME) {
            val v = (amplitude * sin(2.0 * PI * 1000.0 * (phaseOffset + i) / 48_000.0)).roundToInt().toShort()
            buf.putShort(v)
            buf.putShort((-v).toShort())
        }
        return buf.array()
    }

    @Test
    fun bufferProfilesMatchLatencyTargets() {
        assertEquals(9, BufferProfile.LOW_LATENCY.targetFrames)
        assertEquals(27, BufferProfile.LOW_LATENCY.maxFrames)
        assertEquals(20, BufferProfile.STABLE_WIFI.targetFrames)
        assertEquals(60, BufferProfile.STABLE_WIFI.maxFrames)
    }

    @Test
    fun prebufferGatingHoldsPlaybackUntilTargetFrames() {
        val jb = JitterBuffer(profile = BufferProfile.LOW_LATENCY)
        val frame = makeSineFrame()

        for (seq in 0 until BufferProfile.LOW_LATENCY.targetFrames - 1) {
            assertTrue(jb.pushPacket(seq.toLong(), frame))
            assertFalse(jb.ready)
            assertNull(jb.popFrame())
        }

        // Pushing the 9th frame (~45 ms) unlocks playback
        assertTrue(jb.pushPacket((BufferProfile.LOW_LATENCY.targetFrames - 1).toLong(), frame))
        assertTrue(jb.ready)
        assertEquals(9, jb.bufferedFrames)

        val popped = jb.popFrame()
        assertNotNull(popped)
        assertArrayEquals(frame, popped)
        assertEquals(8, jb.bufferedFrames)
    }

    @Test
    fun underrunResetsReadyGateUntilRebuffered() {
        val jb = JitterBuffer(targetFrames = 3, maxFrames = 10)
        val frame = makeSineFrame()

        for (seq in 0L..2L) {
            jb.pushPacket(seq, frame)
        }
        assertTrue(jb.ready)

        repeat(3) {
            assertArrayEquals(frame, jb.popFrame())
        }

        // Next pop on empty queue triggers underrun and re-enables pre-buffer gating
        assertNull(jb.popFrame())
        assertFalse(jb.ready)
        assertEquals(1L, jb.stats().underruns)

        // Single frame is insufficient; requires targetFrames (3) again
        jb.pushPacket(3L, frame)
        assertFalse(jb.ready)
        assertNull(jb.popFrame())
    }

    @Test
    fun packetLossConcealmentIsBoundedAndHandlesUint32Wraparound() {
        val jb = JitterBuffer(targetFrames = 2, maxFrames = 20, maxLossConcealmentFrames = 4)
        val f0 = makeSineFrame(0)
        val f1 = makeSineFrame(240)

        val startSeq = ProtocolConstants.MAX_UINT32 - 1L
        assertTrue(jb.pushPacket(startSeq, f0))
        // Duplicate and late packets must be ignored
        assertFalse(jb.pushPacket(startSeq, f0))
        assertFalse(jb.pushPacket(startSeq - 1L, f0))

        // Jump across uint32 wraparound with 50 lost packets; concealment caps at 4 silence frames
        val afterWrapSeq = 49L
        assertTrue(jb.pushPacket(afterWrapSeq, f1))

        val stats = jb.stats()
        assertEquals(50L, stats.lostPackets)
        assertEquals(2L, stats.lateOrDuplicatePackets)
        assertEquals(6, jb.bufferedFrames)

        assertArrayEquals(f0, jb.popFrame())
        val silence = ByteArray(ProtocolConstants.PAYLOAD_BYTES)
        repeat(4) {
            assertArrayEquals(silence, jb.popFrame())
        }
        assertArrayEquals(f1, jb.popFrame())
    }

    @Test
    fun overflowDropsOldestFramesWhenExceedingMaxFrames() {
        val jb = JitterBuffer(targetFrames = 2, maxFrames = 4)
        val frames = List(6) { idx -> makeSineFrame(idx * 10) }

        frames.forEachIndexed { seq, frame ->
            jb.pushPacket(seq.toLong(), frame)
        }

        assertEquals(4, jb.bufferedFrames)
        assertEquals(2L, jb.stats().overflowDrops)
        assertArrayEquals(frames[2], jb.popFrame())
    }

    @Test
    fun zeroCrossingSampleDropAndInsertPreserveContinuity() {
        val frame = makeSineFrame()
        assertEquals(ProtocolConstants.PAYLOAD_BYTES, frame.size)

        val shortened = JitterBuffer.dropOneStereoSampleZeroCrossing(frame)
        assertEquals(ProtocolConstants.PAYLOAD_BYTES - ProtocolConstants.BYTES_PER_SAMPLE, shortened.size)

        val lengthened = JitterBuffer.insertOneStereoSampleZeroCrossing(frame)
        assertEquals(ProtocolConstants.PAYLOAD_BYTES + ProtocolConstants.BYTES_PER_SAMPLE, lengthened.size)

        // For a 1 kHz sine (amp 12000 @ 48 kHz), neighbor step at zero-crossing is ~1566,
        // so dropping the zero sample yields a 2x step (~3132), well below a full-scale click.
        val shortBuf = ByteBuffer.wrap(shortened).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
        val shortSamples = ShortArray(shortBuf.remaining())
        shortBuf.get(shortSamples)
        var maxShortStep = 0
        for (i in 0 until shortSamples.size - 2) {
            val step = abs(shortSamples[i + 2].toInt() - shortSamples[i].toInt())
            if (step > maxShortStep) {
                maxShortStep = step
            }
        }
        assertTrue("Expected smooth splice on drop, maxShortStep=$maxShortStep", maxShortStep < 3500)

        val longBuf = ByteBuffer.wrap(lengthened).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
        val longSamples = ShortArray(longBuf.remaining())
        longBuf.get(longSamples)
        var maxLongStep = 0
        for (i in 0 until longSamples.size - 2) {
            val step = abs(longSamples[i + 2].toInt() - longSamples[i].toInt())
            if (step > maxLongStep) {
                maxLongStep = step
            }
        }
        assertTrue("Expected smooth splice on insert, maxLongStep=$maxLongStep", maxLongStep < 2000)
    }

    @Test
    fun clockDriftCompensationAdjustsSamplesUnderSustainedOffset() {
        // Fast sender: buffer stays consistently above targetFrames -> drops 1 stereo sample
        val jbFast = JitterBuffer(
            targetFrames = 4,
            maxFrames = 20,
            driftThresholdFrames = 1.5,
            driftCooldownFrames = 10,
        )
        val frame = makeSineFrame()
        for (seq in 0L until 8L) {
            jbFast.pushPacket(seq, frame)
        }

        val fastLengths = mutableListOf<Int>()
        for (nextSeq in 8L until 30L) {
            val out = jbFast.popFrame()
            assertNotNull(out)
            fastLengths.add(out!!.size)
            jbFast.pushPacket(nextSeq, frame)
        }
        assertTrue(fastLengths.contains(ProtocolConstants.PAYLOAD_BYTES - ProtocolConstants.BYTES_PER_SAMPLE))
        assertTrue(jbFast.stats().driftSamplesDropped >= 1L)

        // Slow sender: buffer stays consistently below targetFrames -> inserts 1 stereo sample
        val jbSlow = JitterBuffer(
            targetFrames = 6,
            maxFrames = 20,
            driftThresholdFrames = 1.5,
            driftCooldownFrames = 10,
        )
        for (seq in 0L until 6L) {
            jbSlow.pushPacket(seq, frame)
        }
        repeat(4) {
            assertNotNull(jbSlow.popFrame())
        }

        val slowLengths = mutableListOf<Int>()
        for (nextSeq in 6L until 25L) {
            val out = jbSlow.popFrame()
            assertNotNull(out)
            slowLengths.add(out!!.size)
            jbSlow.pushPacket(nextSeq, frame)
        }
        assertTrue(slowLengths.contains(ProtocolConstants.PAYLOAD_BYTES + ProtocolConstants.BYTES_PER_SAMPLE))
        assertTrue(jbSlow.stats().driftSamplesInserted >= 1L)
    }

    @Test
    fun applyVolumePcm16ScalesAndClampsWithinInt16Range() {
        val raw = ByteBuffer.allocate(8).order(ByteOrder.LITTLE_ENDIAN)
            .putShort(1000)
            .putShort((-1000).toShort())
            .putShort(25_000)
            .putShort((-25_000).toShort())
            .array()

        assertArrayEquals(ByteArray(8), JitterBuffer.applyVolumePcm16(raw, 0.0f))
        assertArrayEquals(raw, JitterBuffer.applyVolumePcm16(raw, 1.0f))

        val half = ByteBuffer.wrap(JitterBuffer.applyVolumePcm16(raw, 0.5f)).order(ByteOrder.LITTLE_ENDIAN)
        assertEquals(500.toShort(), half.short)
        assertEquals((-500).toShort(), half.short)
        assertEquals(12_500.toShort(), half.short)
        assertEquals((-12_500).toShort(), half.short)

        val doubled = ByteBuffer.wrap(JitterBuffer.applyVolumePcm16(raw, 2.0f)).order(ByteOrder.LITTLE_ENDIAN)
        assertEquals(2000.toShort(), doubled.short)
        assertEquals((-2000).toShort(), doubled.short)
        assertEquals(32_767.toShort(), doubled.short)
        assertEquals((-32_768).toShort(), doubled.short)

        assertThrows(IllegalArgumentException::class.java) {
            JitterBuffer.applyVolumePcm16(byteArrayOf(0, 1, 2), 1.0f)
        }
        assertThrows(IllegalArgumentException::class.java) {
            JitterBuffer.applyVolumePcm16(raw, -0.1f)
        }
        assertThrows(IllegalArgumentException::class.java) {
            JitterBuffer.applyVolumePcm16(raw, 2.5f)
        }
    }

    @Test
    fun setProfile_loweringLatencyTrimsOldestFramesImmediatelyAndKeepsSequenceTracking() {
        val jb = JitterBuffer(profile = BufferProfile.STABLE_WIFI)
        val frames = List(20) { idx -> makeSineFrame(idx * 5) }
        frames.forEachIndexed { seq, frame ->
            assertTrue(jb.pushPacket(seq.toLong(), frame))
        }
        assertTrue(jb.ready)
        assertEquals(20, jb.bufferedFrames)

        jb.setProfile(BufferProfile.LOW_LATENCY)

        assertEquals(BufferProfile.LOW_LATENCY, jb.profile)
        assertEquals(9, jb.targetFrames)
        assertEquals(27, jb.maxFrames)
        assertEquals(9, jb.bufferedFrames)
        assertTrue(jb.ready)
        val stats = jb.stats()
        assertEquals(9, stats.targetFrames)
        assertEquals(27, stats.maxFrames)
        assertEquals(11L, stats.overflowDrops)
        // Oldest 11 frames dropped -> next frame popped is sequence 11
        assertArrayEquals(frames[11], jb.popFrame())
        // Sequence tracking preserved -> duplicate seq 19 is rejected, seq 20 is accepted
        assertFalse(jb.pushPacket(19L, frames[19]))
        assertTrue(jb.pushPacket(20L, makeSineFrame(100)))
    }

    @Test
    fun setProfile_raisingLatencyPreservesQueueAndAllowsLargerBuffer() {
        val jb = JitterBuffer(profile = BufferProfile.LOW_LATENCY)
        val frame = makeSineFrame()
        for (seq in 0L until 10L) {
            assertTrue(jb.pushPacket(seq, frame))
        }
        assertTrue(jb.ready)

        jb.setProfile(BufferProfile.STABLE_WIFI)

        assertEquals(BufferProfile.STABLE_WIFI, jb.profile)
        assertEquals(20, jb.targetFrames)
        assertEquals(60, jb.maxFrames)
        assertEquals(10, jb.bufferedFrames)
        assertTrue(jb.ready)
        assertEquals(0L, jb.stats().overflowDrops)

        // Filling beyond old maxFrames (27) should not overflow now
        for (seq in 10L until 40L) {
            assertTrue(jb.pushPacket(seq, frame))
        }
        assertEquals(40, jb.bufferedFrames)
        assertEquals(0L, jb.stats().overflowDrops)
    }

    @Test
    fun setProfile_loweringTargetWhilePrebufferingUnlocksReadyWhenEnoughFramesQueued() {
        val jb = JitterBuffer(profile = BufferProfile.STABLE_WIFI)
        val frame = makeSineFrame()
        for (seq in 0L until 10L) {
            assertTrue(jb.pushPacket(seq, frame))
        }
        assertFalse(jb.ready)

        jb.setProfile(BufferProfile.LOW_LATENCY)

        assertTrue(jb.ready)
        assertEquals(9, jb.bufferedFrames)
    }
}