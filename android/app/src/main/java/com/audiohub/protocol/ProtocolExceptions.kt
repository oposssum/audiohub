package com.audiohub.protocol

/** Base exception thrown when wire data violates the AudioHub v1.0 protocol. */
open class ProtocolException(
    message: String,
    cause: Throwable? = null,
) : IllegalArgumentException(message, cause)

/** Exception thrown for malformed or unsupported TCP JSON Lines control messages. */
class ControlProtocolException(
    val code: String,
    message: String,
    cause: Throwable? = null,
) : ProtocolException(message, cause)

/** Exception thrown for malformed or unsupported UDP discovery datagrams. */
class DiscoveryProtocolException(
    message: String,
    cause: Throwable? = null,
) : ProtocolException(message, cause)