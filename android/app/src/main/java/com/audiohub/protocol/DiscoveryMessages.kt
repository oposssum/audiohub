package com.audiohub.protocol

import java.util.UUID

/** Typed messages exchanged over the UDP Ping-Pong LAN discovery plane (port 45801). */
sealed interface DiscoveryMessage {

    data class Discover(
        val nonce: String,
        val protocolVersion: Int = ProtocolConstants.PROTOCOL_VERSION,
    ) : DiscoveryMessage

    data class Announce(
        val nonce: String,
        val streamId: UUID,
        val publisherName: String,
        val platform: String,
        val tcpPort: Int = ProtocolConstants.DEFAULT_CONTROL_PORT,
        val listeners: Int = 0,
        val maxListeners: Int = ProtocolConstants.MAX_LISTENERS,
        val protocolVersion: Int = ProtocolConstants.PROTOCOL_VERSION,
    ) : DiscoveryMessage

    data class Bye(
        val streamId: UUID,
        val protocolVersion: Int = ProtocolConstants.PROTOCOL_VERSION,
    ) : DiscoveryMessage
}