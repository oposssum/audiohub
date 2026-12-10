package com.audiohub.protocol

import java.util.UUID

/** Fixed audio descriptor embedded inside JOIN_ACCEPT messages. */
data class AudioFormatSpec(
    val sampleRate: Int = ProtocolConstants.SAMPLE_RATE,
    val channels: Int = ProtocolConstants.CHANNELS,
    val sampleWidth: Int = ProtocolConstants.SAMPLE_WIDTH,
    val frameMs: Int = ProtocolConstants.FRAME_MS,
    val payloadBytes: Int = ProtocolConstants.PAYLOAD_BYTES,
)

/** Typed messages exchanged over the TCP JSON Lines control channel (port 45800). */
sealed interface ControlMessage {

    data class Hello(
        val client: String? = null,
        val deviceName: String? = null,
        val protocolVersion: Int = ProtocolConstants.PROTOCOL_VERSION,
    ) : ControlMessage

    data class Join(
        val clientId: UUID,
        val udpPort: Int,
    ) : ControlMessage

    data class JoinAccept(
        val streamId: UUID,
        val publisherName: String? = null,
        val udpPort: Int,
        val audio: AudioFormatSpec = AudioFormatSpec(),
        val protocolVersion: Int = ProtocolConstants.PROTOCOL_VERSION,
    ) : ControlMessage

    data class JoinReject(
        val code: String,
        val message: String,
        val protocolVersion: Int = ProtocolConstants.PROTOCOL_VERSION,
    ) : ControlMessage

    data class Heartbeat(
        val counter: Long,
    ) : ControlMessage

    data object Leave : ControlMessage

    data class StreamStop(
        val reason: String? = null,
    ) : ControlMessage

    data class Error(
        val code: String,
        val message: String,
    ) : ControlMessage
}