package com.audiohub.protocol

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.nio.charset.StandardCharsets
import java.util.UUID

class ProtocolCodecTest {

    companion object {
        private val TEST_STREAM_UUID: UUID =
            UUID.fromString("00112233-4455-6677-8899-aabbccddeeff")
        private val TEST_CLIENT_UUID: UUID =
            UUID.fromString("550e8400-e29b-41d4-a716-446655440000")

        // Exact 34-byte header vector from shared/protocol/test_vectors.md
        private const val REFERENCE_HEADER_HEX =
            "4148010000112233445566778899aabbccddeeff00000007000000000000069003c0"
    }

    @Test
    fun `protocol constants match v1 specification`() {
        assertEquals(0x41.toByte(), ProtocolConstants.MAGIC_0)
        assertEquals(0x48.toByte(), ProtocolConstants.MAGIC_1)
        assertEquals(1, ProtocolConstants.PROTOCOL_VERSION)
        assertEquals(34, ProtocolConstants.HEADER_SIZE)
        assertEquals(48_000, ProtocolConstants.SAMPLE_RATE)
        assertEquals(2, ProtocolConstants.CHANNELS)
        assertEquals(2, ProtocolConstants.SAMPLE_WIDTH)
        assertEquals(5, ProtocolConstants.FRAME_MS)
        assertEquals(240, ProtocolConstants.SAMPLES_PER_FRAME)
        assertEquals(960, ProtocolConstants.PAYLOAD_BYTES)
        assertEquals(45800, ProtocolConstants.DEFAULT_CONTROL_PORT)
        assertEquals(45801, ProtocolConstants.DISCOVERY_PORT)
        assertEquals(4096, ProtocolConstants.MAX_CONTROL_LINE)
        assertEquals(1024, ProtocolConstants.MAX_DISCOVERY_DATAGRAM)
        assertEquals(5, ProtocolConstants.MAX_LISTENERS)
    }

    @Test
    fun `media packet matches 34-byte reference test vector`() {
        val payload = ByteArray(ProtocolConstants.PAYLOAD_BYTES) { index -> (index and 0xFF).toByte() }
        val packet = MediaPacket(
            streamId = TEST_STREAM_UUID,
            sequence = 7L,
            timestampSamples = 1680UL,
            payload = payload,
        )

        val encoded = packet.encode()
        assertEquals(ProtocolConstants.HEADER_SIZE + ProtocolConstants.PAYLOAD_BYTES, encoded.size)
        assertEquals(REFERENCE_HEADER_HEX, encoded.copyOfRange(0, ProtocolConstants.HEADER_SIZE).toHexString())
        assertArrayEquals(payload, encoded.copyOfRange(ProtocolConstants.HEADER_SIZE, encoded.size))

        val decoded = MediaPacket.decode(encoded)
        assertEquals(packet, decoded)
        assertEquals(TEST_STREAM_UUID, decoded.streamId)
        assertEquals(7L, decoded.sequence)
        assertEquals(1680UL, decoded.timestampSamples)
        assertArrayEquals(payload, decoded.payload)
    }

    @Test
    fun `media packet preserves unsigned uint32 and uint64 boundary values`() {
        val payload = byteArrayOf(0x01, 0x02, 0x03, 0x04)
        val packet = MediaPacket(
            streamId = TEST_STREAM_UUID,
            sequence = ProtocolConstants.MAX_UINT32,
            timestampSamples = ULong.MAX_VALUE,
            payload = payload,
        )

        val decoded = MediaPacket.decode(packet.encode())
        assertEquals(ProtocolConstants.MAX_UINT32, decoded.sequence)
        assertEquals(ULong.MAX_VALUE, decoded.timestampSamples)
        assertArrayEquals(payload, decoded.payload)
    }

    @Test
    fun `media packet rejects invalid field bounds and malformed datagrams`() {
        val validPayload = ByteArray(8)

        assertThrows(ProtocolException::class.java) {
            MediaPacket.fromSignedTimestamp(
                TEST_STREAM_UUID,
                sequence = 0L,
                timestampSamples = -1L,
                payload = validPayload,
            )
        }
        assertThrows(ProtocolException::class.java) {
            MediaPacket(TEST_STREAM_UUID, sequence = -1L, timestampSamples = 0UL, payload = validPayload)
        }
        assertThrows(ProtocolException::class.java) {
            MediaPacket(
                TEST_STREAM_UUID,
                sequence = ProtocolConstants.MAX_UINT32 + 1L,
                timestampSamples = 0UL,
                payload = validPayload,
            )
        }
        assertThrows(ProtocolException::class.java) {
            MediaPacket.fromSignedTimestamp(
                TEST_STREAM_UUID,
                sequence = 0L,
                timestampSamples = -1L,
                payload = validPayload,
            )
        }
        assertThrows(ProtocolException::class.java) {
            MediaPacket(
                TEST_STREAM_UUID,
                sequence = 0L,
                timestampSamples = 0UL,
                payload = ByteArray(ProtocolConstants.PAYLOAD_BYTES + 4),
            )
        }
        assertThrows(ProtocolException::class.java) {
            MediaPacket(TEST_STREAM_UUID, sequence = 0L, timestampSamples = 0UL, payload = validPayload, protocolVersion = 2)
        }
        assertThrows(ProtocolException::class.java) {
            MediaPacket(TEST_STREAM_UUID, sequence = 0L, timestampSamples = 0UL, payload = validPayload, flags = 1)
        }

        val validDatagram = MediaPacket(TEST_STREAM_UUID, 1L, 240UL, validPayload).encode()

        // Truncated header (< 34 bytes)
        assertThrows(ProtocolException::class.java) {
            MediaPacket.decode(validDatagram.copyOf(33))
        }

        // Bad magic
        val badMagic = validDatagram.copyOf().apply { this[0] = 'X'.code.toByte() }
        assertThrows(ProtocolException::class.java) {
            MediaPacket.decode(badMagic)
        }

        // Unsupported version
        val badVersion = validDatagram.copyOf().apply { this[2] = 0x02 }
        assertThrows(ProtocolException::class.java) {
            MediaPacket.decode(badVersion)
        }

        // Non-zero flags
        val badFlags = validDatagram.copyOf().apply { this[3] = 0x01 }
        assertThrows(ProtocolException::class.java) {
            MediaPacket.decode(badFlags)
        }

        // Truncated payload
        assertThrows(ProtocolException::class.java) {
            MediaPacket.decode(validDatagram.copyOf(validDatagram.size - 4))
        }

        // Trailing bytes
        assertThrows(ProtocolException::class.java) {
            MediaPacket.decode(validDatagram + byteArrayOf(0, 0, 0, 0))
        }
    }

    @Test
    fun `control messages round-trip and normalize optional fields`() {
        val messages: List<ControlMessage> = listOf(
            ControlMessage.Hello(client = "android-listener", deviceName = "Pixel 7"),
            ControlMessage.Join(clientId = TEST_CLIENT_UUID, udpPort = 51234),
            ControlMessage.JoinAccept(
                streamId = TEST_STREAM_UUID,
                publisherName = "DESKTOP-TEST",
                udpPort = 51234,
            ),
            ControlMessage.JoinReject(
                code = "listener_limit",
                message = "Maximum 5 listeners reached",
            ),
            ControlMessage.Heartbeat(counter = 0L),
            ControlMessage.Heartbeat(counter = 42L),
            ControlMessage.Leave,
            ControlMessage.StreamStop(reason = "publisher_stopped"),
            ControlMessage.Error(
                code = "unsupported_version",
                message = "Expected protocol_version 1",
            ),
        )

        for (message in messages) {
            val wire = ProtocolCodec.encodeControl(message)
            assertEquals('\n'.code.toByte(), wire.last())
            assertTrue(wire.size <= ProtocolConstants.MAX_CONTROL_LINE)
            assertEquals(message, ProtocolCodec.decodeControl(wire))
        }

        val helloMin = ProtocolCodec.decodeControl(
            """{"type":"HELLO","protocol_version":1}""" + "\n"
        ) as ControlMessage.Hello
        assertNull(helloMin.client)
        assertNull(helloMin.deviceName)

        val stopMin = ProtocolCodec.decodeControl("""{"type":"STREAM_STOP"}""" + "\n")
            as ControlMessage.StreamStop
        assertNull(stopMin.reason)
    }

    @Test
    fun `control decoder ignores unknown fields and rejects invalid lines`() {
        val forwardCompatLine =
            """{"type":"JOIN","client_id":"550e8400-e29b-41d4-a716-446655440000","udp_port":51234,"pin":"1234"}""" + "\n"
        val decodedJoin = ProtocolCodec.decodeControl(forwardCompatLine) as ControlMessage.Join
        assertEquals(TEST_CLIENT_UUID, decodedJoin.clientId)
        assertEquals(51234, decodedJoin.udpPort)

        // Exceeds MAX_CONTROL_LINE (4096 bytes)
        val oversized = ("""{"type":"ERROR","code":"x","message":"""" + "a".repeat(4070) + "\"}\n")
            .toByteArray(StandardCharsets.UTF_8)
        assertTrue(oversized.size > ProtocolConstants.MAX_CONTROL_LINE)
        val tooLongEx = assertThrows(ControlProtocolException::class.java) {
            ProtocolCodec.decodeControl(oversized)
        }
        assertEquals("line_too_long", tooLongEx.code)

        // Invalid UTF-8 bytes
        val utf8Ex = assertThrows(ControlProtocolException::class.java) {
            ProtocolCodec.decodeControl(byteArrayOf(0xFF.toByte(), 0xFE.toByte(), 0x0A))
        }
        assertEquals("invalid_utf8", utf8Ex.code)

        // Non-JSON text
        val jsonEx = assertThrows(ControlProtocolException::class.java) {
            ProtocolCodec.decodeControl("not-json\n".toByteArray(StandardCharsets.UTF_8))
        }
        assertEquals("invalid_json", jsonEx.code)

        // Concatenated lines
        assertThrows(ControlProtocolException::class.java) {
            ProtocolCodec.decodeControl("""{"type":"LEAVE"}""" + "\n" + """{"type":"LEAVE"}""" + "\n")
        }

        // Unsupported protocol_version
        val versionEx = assertThrows(ControlProtocolException::class.java) {
            ProtocolCodec.decodeControl("""{"type":"HELLO","protocol_version":2}""" + "\n")
        }
        assertEquals("unsupported_version", versionEx.code)

        // Boolean passed for integer field
        assertThrows(ControlProtocolException::class.java) {
            ProtocolCodec.decodeControl("""{"type":"HELLO","protocol_version":true}""" + "\n")
        }
        assertThrows(ControlProtocolException::class.java) {
            ProtocolCodec.decodeControl(
                """{"type":"JOIN","client_id":"550e8400-e29b-41d4-a716-446655440000","udp_port":true}""" + "\n"
            )
        }

        // Incompatible audio format in JOIN_ACCEPT
        assertThrows(ControlProtocolException::class.java) {
            ProtocolCodec.decodeControl(
                """{"type":"JOIN_ACCEPT","protocol_version":1,"stream_id":"00112233-4455-6677-8899-aabbccddeeff","udp_port":51234,"audio":{"sample_rate":44100,"channels":2,"sample_width":2,"frame_ms":5,"payload_bytes":960}}""" + "\n"
            )
        }
    }

    @Test
    fun `discovery messages round-trip and reject invalid datagrams`() {
        val nonce = ProtocolCodec.generateNonce()
        assertEquals(16, nonce.length)

        val messages: List<DiscoveryMessage> = listOf(
            DiscoveryMessage.Discover(nonce = nonce),
            DiscoveryMessage.Announce(
                nonce = nonce,
                streamId = TEST_STREAM_UUID,
                publisherName = "Pixel 7",
                platform = "android",
                tcpPort = 45800,
                listeners = 1,
                maxListeners = 5,
            ),
            DiscoveryMessage.Bye(streamId = TEST_STREAM_UUID),
        )

        for (message in messages) {
            val datagram = ProtocolCodec.encodeDiscovery(message)
            assertFalse(datagram.last() == '\n'.code.toByte())
            assertTrue(datagram.size <= ProtocolConstants.MAX_DISCOVERY_DATAGRAM)
            assertEquals(message, ProtocolCodec.decodeDiscovery(datagram))
        }

        // Trailing newline is forbidden
        assertThrows(DiscoveryProtocolException::class.java) {
            ProtocolCodec.decodeDiscovery(
                ("""{"type":"DISCOVER","protocol_version":1,"nonce":"abc"}""" + "\n")
                    .toByteArray(StandardCharsets.UTF_8)
            )
        }

        // Oversized (> 1024 bytes)
        val oversized = ("""{"type":"DISCOVER","protocol_version":1,"nonce":"""" + "a".repeat(1000) + "\"}")
            .toByteArray(StandardCharsets.UTF_8)
        assertTrue(oversized.size > ProtocolConstants.MAX_DISCOVERY_DATAGRAM)
        assertThrows(DiscoveryProtocolException::class.java) {
            ProtocolCodec.decodeDiscovery(oversized)
        }

        // Whitespace nonce or wrong version
        assertThrows(DiscoveryProtocolException::class.java) {
            ProtocolCodec.decodeDiscovery(
                """{"type":"DISCOVER","protocol_version":1,"nonce":"ab cd"}"""
                    .toByteArray(StandardCharsets.UTF_8)
            )
        }
        assertThrows(DiscoveryProtocolException::class.java) {
            ProtocolCodec.decodeDiscovery(
                """{"type":"DISCOVER","protocol_version":2,"nonce":"abc"}"""
                    .toByteArray(StandardCharsets.UTF_8)
            )
        }
    }

    private fun ByteArray.toHexString(): String =
        joinToString(separator = "") { byte -> "%02x".format(byte.toInt() and 0xFF) }
}