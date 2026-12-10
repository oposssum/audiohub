package com.audiohub.protocol

import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.UUID

/**
 * Binary UDP media frame carrying 48 kHz stereo s16le PCM audio with a 34-byte big-endian header.
 */
data class MediaPacket(
    val streamId: UUID,
    val sequence: Long,
    val timestampSamples: ULong,
    val payload: ByteArray,
    val protocolVersion: Int = ProtocolConstants.PROTOCOL_VERSION,
    val flags: Int = ProtocolConstants.DEFAULT_FLAGS,
) {
    init {
        if (protocolVersion != ProtocolConstants.PROTOCOL_VERSION) {
            throw ProtocolException("Unsupported media protocol version: $protocolVersion")
        }
        if (flags != ProtocolConstants.DEFAULT_FLAGS) {
            throw ProtocolException("Unsupported non-zero media flags: $flags")
        }
        if (sequence < 0L || sequence > ProtocolConstants.MAX_UINT32) {
            throw ProtocolException("Field 'sequence' must be between 0 and ${ProtocolConstants.MAX_UINT32}")
        }
        if (payload.isEmpty() || payload.size > ProtocolConstants.PAYLOAD_BYTES) {
            throw ProtocolException(
                "Payload length must be between 1 and ${ProtocolConstants.PAYLOAD_BYTES} bytes, got ${payload.size}"
            )
        }
        if (payload.size % ProtocolConstants.BYTES_PER_SAMPLE != 0) {
            throw ProtocolException(
                "Payload length must be divisible by ${ProtocolConstants.BYTES_PER_SAMPLE} bytes, got ${payload.size}"
            )
        }
    }

    /** Encodes the 34-byte header and PCM payload into a single UDP datagram. */
    fun encode(): ByteArray {
        val buffer = ByteBuffer.allocate(ProtocolConstants.HEADER_SIZE + payload.size)
            .order(ByteOrder.BIG_ENDIAN)
        writeHeaderTo(buffer, streamId, sequence, timestampSamples, payload.size, protocolVersion, flags)
        buffer.put(payload)
        return buffer.array()
    }

    override fun equals(other: Any?): Boolean {
        if (this === other) return true
        if (other !is MediaPacket) return false
        return streamId == other.streamId &&
            sequence == other.sequence &&
            timestampSamples == other.timestampSamples &&
            protocolVersion == other.protocolVersion &&
            flags == other.flags &&
            payload.contentEquals(other.payload)
    }

    override fun hashCode(): Int {
        var result = streamId.hashCode()
        result = 31 * result + sequence.hashCode()
        result = 31 * result + timestampSamples.hashCode()
        result = 31 * result + protocolVersion
        result = 31 * result + flags
        result = 31 * result + payload.contentHashCode()
        return result
    }

    companion object {
        /** Creates a [MediaPacket] from a signed 64-bit sample counter, rejecting negative values. */
        fun fromSignedTimestamp(
            streamId: UUID,
            sequence: Long,
            timestampSamples: Long,
            payload: ByteArray,
            protocolVersion: Int = ProtocolConstants.PROTOCOL_VERSION,
            flags: Int = ProtocolConstants.DEFAULT_FLAGS,
        ): MediaPacket {
            if (timestampSamples < 0L) {
                throw ProtocolException("Field 'timestampSamples' must be non-negative")
            }
            return MediaPacket(
                streamId = streamId,
                sequence = sequence,
                timestampSamples = timestampSamples.toULong(),
                payload = payload,
                protocolVersion = protocolVersion,
                flags = flags,
            )
        }

        /** Writes the 34-byte big-endian media header into [buffer]. */
        fun writeHeaderTo(
            buffer: ByteBuffer,
            streamId: UUID,
            sequence: Long,
            timestampSamples: ULong,
            payloadLength: Int,
            protocolVersion: Int = ProtocolConstants.PROTOCOL_VERSION,
            flags: Int = ProtocolConstants.DEFAULT_FLAGS,
        ) {
            buffer.put(ProtocolConstants.MAGIC_0)
            buffer.put(ProtocolConstants.MAGIC_1)
            buffer.put(protocolVersion.toByte())
            buffer.put(flags.toByte())
            buffer.putLong(streamId.mostSignificantBits)
            buffer.putLong(streamId.leastSignificantBits)
            buffer.putInt((sequence and ProtocolConstants.MAX_UINT32).toInt())
            buffer.putLong(timestampSamples.toLong())
            buffer.putShort((payloadLength and 0xFFFF).toShort())
        }

        /** Parses and validates a binary UDP media datagram. */
        fun decode(datagram: ByteArray, length: Int = datagram.size): MediaPacket {
            if (length < 0 || length > datagram.size) {
                throw ProtocolException("Invalid datagram slice length: $length")
            }
            if (length < ProtocolConstants.HEADER_SIZE) {
                throw ProtocolException("Media datagram shorter than ${ProtocolConstants.HEADER_SIZE}-byte header")
            }

            val buffer = ByteBuffer.wrap(datagram, 0, length).order(ByteOrder.BIG_ENDIAN)
            val magic0 = buffer.get()
            val magic1 = buffer.get()
            if (magic0 != ProtocolConstants.MAGIC_0 || magic1 != ProtocolConstants.MAGIC_1) {
                throw ProtocolException("Invalid media packet magic bytes")
            }

            val version = buffer.get().toInt() and 0xFF
            if (version != ProtocolConstants.PROTOCOL_VERSION) {
                throw ProtocolException("Unsupported media protocol version: $version")
            }

            val flags = buffer.get().toInt() and 0xFF
            if (flags != ProtocolConstants.DEFAULT_FLAGS) {
                throw ProtocolException("Unsupported non-zero media flags: $flags")
            }

            val msb = buffer.long
            val lsb = buffer.long
            val streamId = UUID(msb, lsb)
            val sequence = buffer.int.toLong() and ProtocolConstants.MAX_UINT32
            val timestampSamples = buffer.long.toULong()
            val payloadLength = buffer.short.toInt() and 0xFFFF

            if (payloadLength < 1 || payloadLength > ProtocolConstants.PAYLOAD_BYTES) {
                throw ProtocolException("Invalid media payload length: $payloadLength")
            }
            if (payloadLength % ProtocolConstants.BYTES_PER_SAMPLE != 0) {
                throw ProtocolException("Unaligned media payload length: $payloadLength")
            }

            val expectedTotal = ProtocolConstants.HEADER_SIZE + payloadLength
            if (length != expectedTotal) {
                throw ProtocolException(
                    "Media datagram length mismatch: expected $expectedTotal bytes, got $length"
                )
            }

            val payload = ByteArray(payloadLength)
            buffer.get(payload)

            return MediaPacket(
                streamId = streamId,
                sequence = sequence,
                timestampSamples = timestampSamples,
                payload = payload,
                protocolVersion = version,
                flags = flags,
            )
        }
    }
}