package com.audiohub.protocol

/** Shared wire protocol constants for AudioHub v1.0. */
object ProtocolConstants {
    // Fixed PCM audio wire format
    const val SAMPLE_RATE: Int = 48_000
    const val CHANNELS: Int = 2
    const val SAMPLE_WIDTH: Int = 2
    const val BYTES_PER_SAMPLE: Int = CHANNELS * SAMPLE_WIDTH
    const val FRAME_MS: Int = 5
    const val SAMPLES_PER_FRAME: Int = 240
    const val PAYLOAD_BYTES: Int = 960

    // Binary UDP media framing
    const val MAGIC_0: Byte = 0x41 // 'A'
    const val MAGIC_1: Byte = 0x48 // 'H'
    const val PROTOCOL_VERSION: Int = 1
    const val DEFAULT_FLAGS: Int = 0
    const val HEADER_SIZE: Int = 34
    const val MAX_UINT32: Long = 0xFFFF_FFFFL

    // Ports, bounds, and keep-alive timings
    const val DEFAULT_CONTROL_PORT: Int = 45800
    const val DISCOVERY_PORT: Int = 45801
    const val MAX_CONTROL_LINE: Int = 4096
    const val MAX_DISCOVERY_DATAGRAM: Int = 1024
    const val MAX_LISTENERS: Int = 5
    const val HEARTBEAT_INTERVAL_MS: Long = 2_000L
    const val CONNECTION_TIMEOUT_MS: Long = 6_000L

    // Text field bounds
    const val MAX_SHORT_TEXT_LEN: Int = 128
    const val MAX_MESSAGE_TEXT_LEN: Int = 512
    const val MAX_NONCE_LEN: Int = 64
}