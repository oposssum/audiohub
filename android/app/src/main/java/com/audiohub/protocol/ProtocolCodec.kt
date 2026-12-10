package com.audiohub.protocol

import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import org.json.JSONTokener
import java.nio.ByteBuffer
import java.nio.charset.CharacterCodingException
import java.nio.charset.CodingErrorAction
import java.nio.charset.StandardCharsets
import java.security.SecureRandom
import java.util.UUID

/** Serializer and strict validator for TCP JSON Lines control and UDP discovery messages. */
object ProtocolCodec {

    private val secureRandom = SecureRandom()

    /** Generates a cryptographically random hexadecimal discovery nonce. */
    fun generateNonce(numBytes: Int = 8): String {
        if (numBytes < 1 || numBytes > 32) {
            throw DiscoveryProtocolException("numBytes must be between 1 and 32")
        }
        val bytes = ByteArray(numBytes)
        secureRandom.nextBytes(bytes)
        return bytes.joinToString(separator = "") { b -> "%02x".format(b.toInt() and 0xFF) }
    }

    /** Validates and encodes a TCP control message as a UTF-8 JSON Line ending with '\n'. */
    fun encodeControl(message: ControlMessage): ByteArray {
        val json = when (message) {
            is ControlMessage.Hello -> {
                validateControlVersion(message.protocolVersion)
                message.client?.let {
                    validateCleanString(it, "client", ProtocolConstants.MAX_SHORT_TEXT_LEN, ::controlError)
                }
                message.deviceName?.let {
                    validateCleanString(it, "device_name", ProtocolConstants.MAX_SHORT_TEXT_LEN, ::controlError)
                }
                JSONObject().apply {
                    put("type", "HELLO")
                    put("protocol_version", message.protocolVersion)
                    if (message.client != null) put("client", message.client)
                    if (message.deviceName != null) put("device_name", message.deviceName)
                }
            }

            is ControlMessage.Join -> {
                validatePort(message.udpPort, "udp_port", ::controlError)
                JSONObject().apply {
                    put("type", "JOIN")
                    put("client_id", message.clientId.toString())
                    put("udp_port", message.udpPort)
                }
            }

            is ControlMessage.JoinAccept -> {
                validateControlVersion(message.protocolVersion)
                validatePort(message.udpPort, "udp_port", ::controlError)
                validateAudioSpec(message.audio)
                message.publisherName?.let {
                    validateCleanString(it, "publisher_name", ProtocolConstants.MAX_SHORT_TEXT_LEN, ::controlError)
                }
                JSONObject().apply {
                    put("type", "JOIN_ACCEPT")
                    put("protocol_version", message.protocolVersion)
                    put("stream_id", message.streamId.toString())
                    if (message.publisherName != null) put("publisher_name", message.publisherName)
                    put("udp_port", message.udpPort)
                    put(
                        "audio",
                        JSONObject().apply {
                            put("sample_rate", message.audio.sampleRate)
                            put("channels", message.audio.channels)
                            put("sample_width", message.audio.sampleWidth)
                            put("frame_ms", message.audio.frameMs)
                            put("payload_bytes", message.audio.payloadBytes)
                        },
                    )
                }
            }

            is ControlMessage.JoinReject -> {
                validateControlVersion(message.protocolVersion)
                validateCleanString(message.code, "code", ProtocolConstants.MAX_SHORT_TEXT_LEN, ::controlError)
                validateCleanString(message.message, "message", ProtocolConstants.MAX_MESSAGE_TEXT_LEN, ::controlError)
                JSONObject().apply {
                    put("type", "JOIN_REJECT")
                    put("protocol_version", message.protocolVersion)
                    put("code", message.code)
                    put("message", message.message)
                }
            }

            is ControlMessage.Heartbeat -> {
                if (message.counter < 0L) {
                    throw ControlProtocolException("invalid_message", "Field 'counter' must be non-negative")
                }
                JSONObject().apply {
                    put("type", "HEARTBEAT")
                    put("counter", message.counter)
                }
            }

            is ControlMessage.Leave -> JSONObject().apply {
                put("type", "LEAVE")
            }

            is ControlMessage.StreamStop -> {
                message.reason?.let {
                    validateCleanString(it, "reason", ProtocolConstants.MAX_SHORT_TEXT_LEN, ::controlError)
                }
                JSONObject().apply {
                    put("type", "STREAM_STOP")
                    if (message.reason != null) put("reason", message.reason)
                }
            }

            is ControlMessage.Error -> {
                validateCleanString(message.code, "code", ProtocolConstants.MAX_SHORT_TEXT_LEN, ::controlError)
                validateCleanString(message.message, "message", ProtocolConstants.MAX_MESSAGE_TEXT_LEN, ::controlError)
                JSONObject().apply {
                    put("type", "ERROR")
                    put("code", message.code)
                    put("message", message.message)
                }
            }
        }

        val encoded = (json.toString() + "\n").toByteArray(StandardCharsets.UTF_8)
        if (encoded.size > ProtocolConstants.MAX_CONTROL_LINE) {
            throw ControlProtocolException(
                "line_too_long",
                "Encoded control line exceeds ${ProtocolConstants.MAX_CONTROL_LINE} bytes",
            )
        }
        return encoded
    }

    /** Decodes and validates a single TCP control line from raw UTF-8 bytes. */
    fun decodeControl(rawLine: ByteArray, length: Int = rawLine.size): ControlMessage {
        if (length < 0 || length > rawLine.size) {
            throw ControlProtocolException("invalid_message", "Invalid control slice length: $length")
        }
        if (length == 0) {
            throw ControlProtocolException("invalid_message", "Empty control line")
        }
        if (length > ProtocolConstants.MAX_CONTROL_LINE) {
            throw ControlProtocolException(
                "line_too_long",
                "Control line exceeds maximum length of ${ProtocolConstants.MAX_CONTROL_LINE} bytes",
            )
        }

        var bodyLength = length
        if (bodyLength >= 2 && rawLine[bodyLength - 2] == '\r'.code.toByte() && rawLine[bodyLength - 1] == '\n'.code.toByte()) {
            bodyLength -= 2
        } else if (rawLine[bodyLength - 1] == '\n'.code.toByte()) {
            bodyLength -= 1
        }

        for (i in 0 until bodyLength) {
            val b = rawLine[i]
            if (b == '\n'.code.toByte() || b == '\r'.code.toByte()) {
                throw ControlProtocolException("invalid_message", "Control message must not contain embedded newlines")
            }
        }

        val text = decodeStrictUtf8(rawLine, bodyLength) { msg ->
            ControlProtocolException("invalid_utf8", msg)
        }
        return decodeControl(text)
    }

    /** Decodes and validates a single TCP control line from a UTF-8 string. */
    fun decodeControl(line: String): ControlMessage {
        val raw = line.toByteArray(StandardCharsets.UTF_8)
        if (raw.size > ProtocolConstants.MAX_CONTROL_LINE) {
            throw ControlProtocolException(
                "line_too_long",
                "Control line exceeds maximum length of ${ProtocolConstants.MAX_CONTROL_LINE} bytes",
            )
        }
        val body = line.removeSuffix("\n").removeSuffix("\r")
        if (body.isEmpty()) {
            throw ControlProtocolException("invalid_message", "Empty control line")
        }
        if (body.contains('\n') || body.contains('\r')) {
            throw ControlProtocolException("invalid_message", "Control message must not contain embedded newlines")
        }

        val obj = parseStrictJsonObject(body) { code, msg -> ControlProtocolException(code, msg) }
        val type = requireControlType(obj)

        return when (type) {
            "HELLO" -> {
                validateControlVersionField(obj)
                val client = optionalCleanString(obj, "client", ProtocolConstants.MAX_SHORT_TEXT_LEN, ::controlError)
                val deviceName = optionalCleanString(obj, "device_name", ProtocolConstants.MAX_SHORT_TEXT_LEN, ::controlError)
                ControlMessage.Hello(
                    client = client,
                    deviceName = deviceName,
                    protocolVersion = ProtocolConstants.PROTOCOL_VERSION,
                )
            }

            "JOIN" -> {
                val clientId = requireUuid(obj, "client_id", ::controlError)
                val udpPort = requireIntInRange(obj, "udp_port", 1, 65535, ::controlError)
                ControlMessage.Join(clientId = clientId, udpPort = udpPort)
            }

            "JOIN_ACCEPT" -> {
                validateControlVersionField(obj)
                val streamId = requireUuid(obj, "stream_id", ::controlError)
                val publisherName = optionalCleanString(
                    obj,
                    "publisher_name",
                    ProtocolConstants.MAX_SHORT_TEXT_LEN,
                    ::controlError,
                )
                val udpPort = requireIntInRange(obj, "udp_port", 1, 65535, ::controlError)
                val audio = requireAudioSpec(obj)
                ControlMessage.JoinAccept(
                    streamId = streamId,
                    publisherName = publisherName,
                    udpPort = udpPort,
                    audio = audio,
                    protocolVersion = ProtocolConstants.PROTOCOL_VERSION,
                )
            }

            "JOIN_REJECT" -> {
                validateControlVersionField(obj)
                val code = requireCleanString(obj, "code", ProtocolConstants.MAX_SHORT_TEXT_LEN, ::controlError)
                val message = requireCleanString(obj, "message", ProtocolConstants.MAX_MESSAGE_TEXT_LEN, ::controlError)
                ControlMessage.JoinReject(
                    code = code,
                    message = message,
                    protocolVersion = ProtocolConstants.PROTOCOL_VERSION,
                )
            }

            "HEARTBEAT" -> {
                val counter = requireLongInRange(obj, "counter", 0L, Long.MAX_VALUE, ::controlError)
                ControlMessage.Heartbeat(counter = counter)
            }

            "LEAVE" -> ControlMessage.Leave

            "STREAM_STOP" -> {
                val reason = optionalCleanString(obj, "reason", ProtocolConstants.MAX_SHORT_TEXT_LEN, ::controlError)
                ControlMessage.StreamStop(reason = reason)
            }

            "ERROR" -> {
                val code = requireCleanString(obj, "code", ProtocolConstants.MAX_SHORT_TEXT_LEN, ::controlError)
                val message = requireCleanString(obj, "message", ProtocolConstants.MAX_MESSAGE_TEXT_LEN, ::controlError)
                ControlMessage.Error(code = code, message = message)
            }

            else -> throw ControlProtocolException("invalid_message", "Unsupported control message type: $type")
        }
    }

    /** Validates and encodes a UDP discovery message as compact UTF-8 JSON without trailing newline. */
    fun encodeDiscovery(message: DiscoveryMessage): ByteArray {
        val json = when (message) {
            is DiscoveryMessage.Discover -> {
                validateDiscoveryVersion(message.protocolVersion)
                validateNonce(message.nonce)
                JSONObject().apply {
                    put("type", "DISCOVER")
                    put("protocol_version", message.protocolVersion)
                    put("nonce", message.nonce)
                }
            }

            is DiscoveryMessage.Announce -> {
                validateDiscoveryVersion(message.protocolVersion)
                validateNonce(message.nonce)
                validateCleanString(
                    message.publisherName,
                    "publisher_name",
                    ProtocolConstants.MAX_SHORT_TEXT_LEN,
                    ::discoveryError,
                )
                validateCleanString(
                    message.platform,
                    "platform",
                    ProtocolConstants.MAX_SHORT_TEXT_LEN,
                    ::discoveryError,
                )
                validatePort(message.tcpPort, "tcp_port", ::discoveryError)
                if (message.listeners < 0 || message.listeners > ProtocolConstants.MAX_LISTENERS) {
                    throw DiscoveryProtocolException("Field 'listeners' must be between 0 and ${ProtocolConstants.MAX_LISTENERS}")
                }
                if (message.maxListeners < 1 || message.maxListeners > ProtocolConstants.MAX_LISTENERS) {
                    throw DiscoveryProtocolException("Field 'max_listeners' must be between 1 and ${ProtocolConstants.MAX_LISTENERS}")
                }
                if (message.listeners > message.maxListeners) {
                    throw DiscoveryProtocolException("Field 'listeners' must not exceed 'max_listeners'")
                }
                JSONObject().apply {
                    put("type", "ANNOUNCE")
                    put("protocol_version", message.protocolVersion)
                    put("nonce", message.nonce)
                    put("stream_id", message.streamId.toString())
                    put("publisher_name", message.publisherName)
                    put("platform", message.platform)
                    put("tcp_port", message.tcpPort)
                    put("listeners", message.listeners)
                    put("max_listeners", message.maxListeners)
                }
            }

            is DiscoveryMessage.Bye -> {
                validateDiscoveryVersion(message.protocolVersion)
                JSONObject().apply {
                    put("type", "BYE")
                    put("protocol_version", message.protocolVersion)
                    put("stream_id", message.streamId.toString())
                }
            }
        }

        val encoded = json.toString().toByteArray(StandardCharsets.UTF_8)
        if (encoded.size > ProtocolConstants.MAX_DISCOVERY_DATAGRAM) {
            throw DiscoveryProtocolException(
                "Encoded discovery datagram exceeds ${ProtocolConstants.MAX_DISCOVERY_DATAGRAM} bytes"
            )
        }
        return encoded
    }

    /** Decodes and validates a UDP discovery datagram. */
    fun decodeDiscovery(datagram: ByteArray, length: Int = datagram.size): DiscoveryMessage {
        if (length < 0 || length > datagram.size) {
            throw DiscoveryProtocolException("Invalid discovery datagram slice length: $length")
        }
        if (length == 0) {
            throw DiscoveryProtocolException("Empty discovery datagram")
        }
        if (length > ProtocolConstants.MAX_DISCOVERY_DATAGRAM) {
            throw DiscoveryProtocolException(
                "Discovery datagram exceeds maximum length of ${ProtocolConstants.MAX_DISCOVERY_DATAGRAM} bytes"
            )
        }
        val lastByte = datagram[length - 1]
        if (lastByte == '\n'.code.toByte() || lastByte == '\r'.code.toByte()) {
            throw DiscoveryProtocolException("Discovery datagram must not end with a newline")
        }

        val text = decodeStrictUtf8(datagram, length) { msg -> DiscoveryProtocolException(msg) }
        val obj = parseStrictJsonObject(text) { _, msg -> DiscoveryProtocolException(msg) }

        val typeRaw = obj.opt("type")
        if (typeRaw !is String || typeRaw.isEmpty()) {
            throw DiscoveryProtocolException("Discovery message must contain a non-empty string 'type'")
        }

        val version = requireIntInRange(
            obj,
            "protocol_version",
            ProtocolConstants.PROTOCOL_VERSION,
            ProtocolConstants.PROTOCOL_VERSION,
            ::discoveryError,
        )

        return when (typeRaw) {
            "DISCOVER" -> {
                val nonce = requireNonce(obj)
                DiscoveryMessage.Discover(nonce = nonce, protocolVersion = version)
            }

            "ANNOUNCE" -> {
                val nonce = requireNonce(obj)
                val streamId = requireUuid(obj, "stream_id", ::discoveryError)
                val publisherName = requireCleanString(
                    obj,
                    "publisher_name",
                    ProtocolConstants.MAX_SHORT_TEXT_LEN,
                    ::discoveryError,
                )
                val platform = requireCleanString(
                    obj,
                    "platform",
                    ProtocolConstants.MAX_SHORT_TEXT_LEN,
                    ::discoveryError,
                )
                val tcpPort = requireIntInRange(obj, "tcp_port", 1, 65535, ::discoveryError)
                val listeners = requireIntInRange(
                    obj,
                    "listeners",
                    0,
                    ProtocolConstants.MAX_LISTENERS,
                    ::discoveryError,
                )
                val maxListeners = requireIntInRange(
                    obj,
                    "max_listeners",
                    1,
                    ProtocolConstants.MAX_LISTENERS,
                    ::discoveryError,
                )
                if (listeners > maxListeners) {
                    throw DiscoveryProtocolException("Field 'listeners' must not exceed 'max_listeners'")
                }
                DiscoveryMessage.Announce(
                    nonce = nonce,
                    streamId = streamId,
                    publisherName = publisherName,
                    platform = platform,
                    tcpPort = tcpPort,
                    listeners = listeners,
                    maxListeners = maxListeners,
                    protocolVersion = version,
                )
            }

            "BYE" -> {
                val streamId = requireUuid(obj, "stream_id", ::discoveryError)
                DiscoveryMessage.Bye(streamId = streamId, protocolVersion = version)
            }

            else -> throw DiscoveryProtocolException("Unsupported discovery message type: $typeRaw")
        }
    }

    private fun controlError(message: String): ControlProtocolException =
        ControlProtocolException("invalid_message", message)

    private fun discoveryError(message: String): DiscoveryProtocolException =
        DiscoveryProtocolException(message)

    private fun validateControlVersion(version: Int) {
        if (version != ProtocolConstants.PROTOCOL_VERSION) {
            throw ControlProtocolException(
                "unsupported_version",
                "Expected protocol_version ${ProtocolConstants.PROTOCOL_VERSION}, got $version",
            )
        }
    }

    private fun validateDiscoveryVersion(version: Int) {
        if (version != ProtocolConstants.PROTOCOL_VERSION) {
            throw DiscoveryProtocolException(
                "Expected protocol_version ${ProtocolConstants.PROTOCOL_VERSION}, got $version"
            )
        }
    }

    private fun validateControlVersionField(obj: JSONObject) {
        if (!obj.has("protocol_version") || obj.isNull("protocol_version")) {
            throw ControlProtocolException("unsupported_version", "Missing required 'protocol_version' field")
        }
        val raw = obj.get("protocol_version")
        val value = extractStrictLong(raw)
            ?: throw ControlProtocolException("unsupported_version", "Field 'protocol_version' must be an integer")
        if (value != ProtocolConstants.PROTOCOL_VERSION.toLong()) {
            throw ControlProtocolException(
                "unsupported_version",
                "Expected protocol_version ${ProtocolConstants.PROTOCOL_VERSION}, got $value",
            )
        }
    }

    private fun requireControlType(obj: JSONObject): String {
        val raw = obj.opt("type")
        if (raw !is String || raw.isEmpty()) {
            throw ControlProtocolException("invalid_message", "Control message must contain a non-empty string 'type'")
        }
        return raw
    }

    private fun validatePort(port: Int, fieldName: String, errorFactory: (String) -> ProtocolException) {
        if (port < 1 || port > 65535) {
            throw errorFactory("Field '$fieldName' must be between 1 and 65535")
        }
    }

    private fun validateAudioSpec(audio: AudioFormatSpec) {
        if (audio.sampleRate != ProtocolConstants.SAMPLE_RATE ||
            audio.channels != ProtocolConstants.CHANNELS ||
            audio.sampleWidth != ProtocolConstants.SAMPLE_WIDTH ||
            audio.frameMs != ProtocolConstants.FRAME_MS ||
            audio.payloadBytes != ProtocolConstants.PAYLOAD_BYTES
        ) {
            throw ControlProtocolException("invalid_message", "Unsupported audio format in JOIN_ACCEPT")
        }
    }

    private fun requireAudioSpec(obj: JSONObject): AudioFormatSpec {
        if (!obj.has("audio") || obj.isNull("audio")) {
            throw ControlProtocolException("invalid_message", "Missing required 'audio' field")
        }
        val audioObj = obj.opt("audio") as? JSONObject
            ?: throw ControlProtocolException("invalid_message", "Field 'audio' must be a JSON object")

        val spec = AudioFormatSpec(
            sampleRate = requireIntInRange(audioObj, "sample_rate", 1, 1_000_000, ::controlError),
            channels = requireIntInRange(audioObj, "channels", 1, 16, ::controlError),
            sampleWidth = requireIntInRange(audioObj, "sample_width", 1, 8, ::controlError),
            frameMs = requireIntInRange(audioObj, "frame_ms", 1, 1_000, ::controlError),
            payloadBytes = requireIntInRange(audioObj, "payload_bytes", 1, 65_536, ::controlError),
        )
        validateAudioSpec(spec)
        return spec
    }

    private fun requireNonce(obj: JSONObject): String {
        val nonce = requireCleanString(obj, "nonce", ProtocolConstants.MAX_NONCE_LEN, ::discoveryError)
        validateNonce(nonce)
        return nonce
    }

    private fun validateNonce(nonce: String) {
        validateCleanString(nonce, "nonce", ProtocolConstants.MAX_NONCE_LEN, ::discoveryError)
        for (ch in nonce) {
            if (ch.code >= 0x80 || ch.isWhitespace()) {
                throw DiscoveryProtocolException("Field 'nonce' must contain only non-whitespace ASCII characters")
            }
        }
    }

    private fun requireUuid(
        obj: JSONObject,
        fieldName: String,
        errorFactory: (String) -> ProtocolException,
    ): UUID {
        val text = requireCleanString(obj, fieldName, 64, errorFactory)
        for (ch in text) {
            if (ch.code >= 0x80 || ch.isWhitespace()) {
                throw errorFactory("Field '$fieldName' must be a valid UUID string")
            }
        }
        return try {
            UUID.fromString(text)
        } catch (exc: IllegalArgumentException) {
            throw errorFactory("Field '$fieldName' must be a valid UUID string")
        }
    }

    private fun optionalCleanString(
        obj: JSONObject,
        fieldName: String,
        maxLen: Int,
        errorFactory: (String) -> ProtocolException,
    ): String? {
        if (!obj.has(fieldName) || obj.isNull(fieldName)) {
            return null
        }
        return requireCleanString(obj, fieldName, maxLen, errorFactory)
    }

    private fun requireCleanString(
        obj: JSONObject,
        fieldName: String,
        maxLen: Int,
        errorFactory: (String) -> ProtocolException,
    ): String {
        if (!obj.has(fieldName) || obj.isNull(fieldName)) {
            throw errorFactory("Missing required '$fieldName' field")
        }
        val raw = obj.get(fieldName)
        if (raw !is String) {
            throw errorFactory("Field '$fieldName' must be a string")
        }
        validateCleanString(raw, fieldName, maxLen, errorFactory)
        return raw
    }

    private fun validateCleanString(
        value: String,
        fieldName: String,
        maxLen: Int,
        errorFactory: (String) -> ProtocolException,
    ) {
        if (value.isEmpty()) {
            throw errorFactory("Field '$fieldName' must not be empty")
        }
        if (value.length > maxLen) {
            throw errorFactory("Field '$fieldName' exceeds maximum length of $maxLen")
        }
        for (ch in value) {
            val code = ch.code
            if (code < 0x20 || code == 0x7F) {
                throw errorFactory("Field '$fieldName' must not contain control characters")
            }
        }
    }

    private fun requireIntInRange(
        obj: JSONObject,
        fieldName: String,
        minValue: Int,
        maxValue: Int,
        errorFactory: (String) -> ProtocolException,
    ): Int {
        val value = requireLongInRange(obj, fieldName, minValue.toLong(), maxValue.toLong(), errorFactory)
        return value.toInt()
    }

    private fun requireLongInRange(
        obj: JSONObject,
        fieldName: String,
        minValue: Long,
        maxValue: Long,
        errorFactory: (String) -> ProtocolException,
    ): Long {
        if (!obj.has(fieldName) || obj.isNull(fieldName)) {
            throw errorFactory("Missing required '$fieldName' field")
        }
        val value = extractStrictLong(obj.get(fieldName))
            ?: throw errorFactory("Field '$fieldName' must be an integer")
        if (value < minValue || value > maxValue) {
            throw errorFactory("Field '$fieldName' must be between $minValue and $maxValue")
        }
        return value
    }

    private fun extractStrictLong(raw: Any?): Long? {
        return when (raw) {
            is Byte -> raw.toLong()
            is Short -> raw.toLong()
            is Int -> raw.toLong()
            is Long -> raw
            else -> null
        }
    }

    private fun decodeStrictUtf8(
        bytes: ByteArray,
        length: Int,
        errorFactory: (String) -> ProtocolException,
    ): String {
        val decoder = StandardCharsets.UTF_8
            .newDecoder()
            .onMalformedInput(CodingErrorAction.REPORT)
            .onUnmappableCharacter(CodingErrorAction.REPORT)
        return try {
            decoder.decode(ByteBuffer.wrap(bytes, 0, length)).toString()
        } catch (exc: CharacterCodingException) {
            throw errorFactory("Invalid UTF-8 byte sequence")
        }
    }

    private fun parseStrictJsonObject(
        text: String,
        errorFactory: (String, String) -> ProtocolException,
    ): JSONObject {
        val trimmed = text.trim()
        if (!trimmed.startsWith("{") || !trimmed.endsWith("}")) {
            throw errorFactory("invalid_json", "JSON payload must be an object")
        }
        val parsed = try {
            JSONTokener(trimmed).nextValue()
        } catch (exc: JSONException) {
            throw errorFactory("invalid_json", "Invalid JSON payload: ${exc.message}")
        }
        if (parsed !is JSONObject) {
            throw errorFactory("invalid_message", "JSON payload must be an object")
        }
        rejectNonFiniteNumbers(parsed, errorFactory)
        return parsed
    }

    private fun rejectNonFiniteNumbers(
        value: Any?,
        errorFactory: (String, String) -> ProtocolException,
    ) {
        when (value) {
            is Double -> if (!value.isFinite()) {
                throw errorFactory("invalid_json", "Non-finite JSON numbers are not supported")
            }
            is Float -> if (!value.isFinite()) {
                throw errorFactory("invalid_json", "Non-finite JSON numbers are not supported")
            }
            is JSONObject -> {
                val keys = value.keys()
                while (keys.hasNext()) {
                    rejectNonFiniteNumbers(value.get(keys.next()), errorFactory)
                }
            }
            is JSONArray -> {
                for (i in 0 until value.length()) {
                    rejectNonFiniteNumbers(value.get(i), errorFactory)
                }
            }
        }
    }
}