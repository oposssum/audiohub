package com.audiohub.listener

import com.audiohub.logging.AppLog
import com.audiohub.protocol.ControlMessage
import com.audiohub.protocol.ControlProtocolException
import com.audiohub.protocol.MediaPacket
import com.audiohub.protocol.ProtocolCodec
import com.audiohub.protocol.ProtocolConstants
import com.audiohub.protocol.ProtocolException
import com.audiohub.service.PublisherEngine
import java.io.BufferedInputStream
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetSocketAddress
import java.net.Socket
import java.net.SocketException
import java.net.SocketTimeoutException
import java.nio.charset.StandardCharsets
import java.util.UUID
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

/** Listener connection states defined by AudioHub Protocol v1.0. */
enum class ListenerState {
    DISCONNECTED,
    CONNECTING,
    CONNECTED,
    PLAYING,
    ERROR,
}

/** Thread-safe point-in-time Listener status snapshot for UI observation. */
data class ListenerStatus(
    val state: ListenerState,
    val host: String,
    val tcpPort: Int,
    val localUdpPort: Int,
    val streamId: String?,
    val publisherName: String,
    val packetsReceived: Long,
    val bytesReceived: Long,
    val autoReconnect: Boolean,
    val lastError: String,
    val terminalFailure: Boolean = false,
)

/**
 * Pure-JVM network client for the Android AudioHub Listener.
 *
 * Implements:
 * - Ephemeral UDP media socket binding (`0.0.0.0:0`, multi-instance safe).
 * - TCP v1.0 control handshake (`HELLO` -> `JOIN` -> `JOIN_ACCEPT` / `JOIN_REJECT`).
 * - Bidirectional `HEARTBEAT` (`2.0 s`), silence timeout (`6.0 s`), graceful `LEAVE`, and
 *   `STREAM_STOP` handling.
 * - `streamId`-filtered UDP media reception into [JitterBuffer].
 * - Optional exponential-backoff `autoReconnect` on unexpected disconnects or timeouts.
 */
class ListenerClient(
    private val jitterBuffer: JitterBuffer,
    private val deviceName: String = PublisherEngine.resolveDefaultDeviceName(),
    private val heartbeatIntervalMs: Long = ProtocolConstants.HEARTBEAT_INTERVAL_MS,
    private val connectionTimeoutMs: Long = ProtocolConstants.CONNECTION_TIMEOUT_MS,
    private val connectTimeoutMs: Int = 3_000,
    private val initialReconnectDelayMs: Long = 500L,
    private val maxReconnectDelayMs: Long = 8_000L,
    private val onStateChanged: ((ListenerStatus) -> Unit)? = null,
) {
    companion object {
        private const val TAG = "ListenerClient"
        private const val CLIENT_IDENTIFIER = "android-listener"
    }

    private class NonRetriableProtocolFailure(
        val code: String,
        message: String,
    ) : IllegalStateException(message)

    private val clientId: UUID = UUID.randomUUID()
    private val sessionLock = Any()
    private val sessionGeneration = AtomicLong(0L)

    @Volatile
    private var state: ListenerState = ListenerState.DISCONNECTED

    @Volatile
    private var targetHost: String = ""

    @Volatile
    private var targetTcpPort: Int = ProtocolConstants.DEFAULT_CONTROL_PORT

    @Volatile
    private var boundUdpPort: Int = 0

    @Volatile
    private var activeStreamId: UUID? = null

    @Volatile
    private var activePublisherName: String = ""

    @Volatile
    private var autoReconnectEnabled: Boolean = false

    @Volatile
    private var lastStreamStopReason: String? = null

    @Volatile
    private var lastError: String = ""

    @Volatile
    private var terminalFailure: Boolean = false

    private val packetsReceived = AtomicLong(0L)
    private val bytesReceived = AtomicLong(0L)

    private val activeTcpSocket = AtomicReference<Socket?>(null)
    private val activeUdpSocket = AtomicReference<DatagramSocket?>(null)
    private var sessionThread: Thread? = null

    fun status(): ListenerStatus = ListenerStatus(
        state = state,
        host = targetHost,
        tcpPort = targetTcpPort,
        localUdpPort = boundUdpPort,
        streamId = activeStreamId?.toString(),
        publisherName = activePublisherName,
        packetsReceived = packetsReceived.get(),
        bytesReceived = bytesReceived.get(),
        autoReconnect = autoReconnectEnabled,
        lastError = lastError,
        terminalFailure = terminalFailure,
    )

    fun setAutoReconnect(enabled: Boolean) {
        autoReconnectEnabled = enabled
        emitStatus()
    }

    /**
     * Connects asynchronously to the Publisher at [host]:[tcpPort].
     */
    fun connect(
        host: String,
        tcpPort: Int = ProtocolConstants.DEFAULT_CONTROL_PORT,
        autoReconnect: Boolean = false,
    ) {
        val cleanHost = host.trim()
        require(cleanHost.isNotEmpty()) { "Publisher host must not be empty" }
        require(tcpPort in 1..65535) { "Invalid TCP port: $tcpPort" }

        disconnect()

        val gen = sessionGeneration.incrementAndGet()
        synchronized(sessionLock) {
            targetHost = cleanHost
            targetTcpPort = tcpPort
            autoReconnectEnabled = autoReconnect
            activeStreamId = null
            activePublisherName = ""
            boundUdpPort = 0
            lastError = ""
            terminalFailure = false
            packetsReceived.set(0L)
            bytesReceived.set(0L)
            jitterBuffer.reset()
            state = ListenerState.CONNECTING

            sessionThread = Thread(
                { runConnectionLifecycle(gen, cleanHost, tcpPort) },
                "audiohub-listener-session-$gen",
            ).apply {
                isDaemon = true
                start()
            }
        }
        emitStatus()
    }

    /**
     * Gracefully disconnects from the Publisher (sending `LEAVE` if connected), stops background
     * workers, and resets the [JitterBuffer].
     */
    fun disconnect() {
        val threadToJoin: Thread?
        synchronized(sessionLock) {
            sessionGeneration.incrementAndGet()
            autoReconnectEnabled = false
            threadToJoin = sessionThread
            sessionThread = null
        }

        val tcp = activeTcpSocket.getAndSet(null)
        if (tcp != null && !tcp.isClosed) {
            runCatching {
                val wire = ProtocolCodec.encodeControl(ControlMessage.Leave)
                tcp.getOutputStream().write(wire)
                tcp.getOutputStream().flush()
            }
            runCatching { tcp.close() }
        }

        val udp = activeUdpSocket.getAndSet(null)
        if (udp != null && !udp.isClosed) {
            runCatching { udp.close() }
        }

        if (threadToJoin != null && threadToJoin !== Thread.currentThread()) {
            runCatching { threadToJoin.join(1_000L) }
        }

        jitterBuffer.reset()
        activeStreamId = null
        activePublisherName = ""
        boundUdpPort = 0
        lastError = ""
        terminalFailure = false
        state = ListenerState.DISCONNECTED
        emitStatus()
    }

    private fun isCurrentSession(gen: Long): Boolean = sessionGeneration.get() == gen

    private fun runConnectionLifecycle(gen: Long, host: String, tcpPort: Int) {
        var backoffMs = initialReconnectDelayMs.coerceAtLeast(25L)

        while (isCurrentSession(gen)) {
            if (state != ListenerState.CONNECTING) {
                state = ListenerState.CONNECTING
                emitStatus()
            }

            try {
                lastStreamStopReason = null
                runSingleSession(gen, host, tcpPort)
                // Clean remote termination (e.g., STREAM_STOP)
                if (!isCurrentSession(gen)) {
                    return
                }
                val stopReason = lastStreamStopReason
                if (stopReason == "publisher_kicked") {
                    autoReconnectEnabled = false
                }
                if (!autoReconnectEnabled) {
                    jitterBuffer.reset()
                    activeStreamId = null
                    boundUdpPort = 0
                    state = ListenerState.DISCONNECTED
                    emitStatus()
                    return
                }
            } catch (fatal: NonRetriableProtocolFailure) {
                if (!isCurrentSession(gen)) {
                    return
                }
                AppLog.w(TAG, "Non-retriable protocol rejection (${fatal.code}): ${fatal.message}")
                jitterBuffer.reset()
                activeStreamId = null
                boundUdpPort = 0
                lastError = fatal.message ?: fatal.code
                terminalFailure = true
                state = ListenerState.ERROR
                emitStatus()
                return
            } catch (t: Throwable) {
                if (!isCurrentSession(gen)) {
                    return
                }
                val reason = t.message ?: t.javaClass.simpleName
                AppLog.w(TAG, "Listener session interrupted: $reason")
                jitterBuffer.reset()
                activeStreamId = null
                boundUdpPort = 0
                lastError = reason
                terminalFailure = false
                state = ListenerState.ERROR
                emitStatus()

                if (!autoReconnectEnabled) {
                    return
                }
            }

            // Exponential backoff before reconnect attempt
            val sleepEnd = System.currentTimeMillis() + backoffMs
            while (isCurrentSession(gen) && autoReconnectEnabled && System.currentTimeMillis() < sleepEnd) {
                val slice = minOf(25L, sleepEnd - System.currentTimeMillis())
                if (slice > 0L) {
                    try {
                        Thread.sleep(slice)
                    } catch (_: InterruptedException) {
                        return
                    }
                }
            }
            if (!isCurrentSession(gen) || !autoReconnectEnabled) {
                if (isCurrentSession(gen) && state != ListenerState.ERROR) {
                    state = ListenerState.DISCONNECTED
                    emitStatus()
                }
                return
            }
            backoffMs = minOf(backoffMs * 2L, maxReconnectDelayMs.coerceAtLeast(backoffMs))
        }
    }

    private fun runSingleSession(gen: Long, host: String, tcpPort: Int) {
        var tcpSocket: Socket? = null
        var udpSocket: DatagramSocket? = null
        var udpReceiverThread: Thread? = null
        var heartbeatThread: Thread? = null
        val sessionActive = AtomicBoolean(true)

        try {
            // 1. Bind ephemeral UDP media socket (0.0.0.0:0, multi-instance safe)
            udpSocket = DatagramSocket(null).apply {
                reuseAddress = true
                bind(InetSocketAddress(0))
            }
            val localUdp = udpSocket.localPort
            boundUdpPort = localUdp
            activeUdpSocket.set(udpSocket)

            // 2. Connect TCP control socket
            tcpSocket = Socket().apply {
                tcpNoDelay = true
                connect(InetSocketAddress(host, tcpPort), connectTimeoutMs)
                soTimeout = connectionTimeoutMs.toInt().coerceAtLeast(100)
            }
            activeTcpSocket.set(tcpSocket)

            val input = BufferedInputStream(tcpSocket.getInputStream())
            val output = tcpSocket.getOutputStream()
            val writeLock = Any()

            // 3. Handshake: HELLO -> JOIN -> JOIN_ACCEPT / JOIN_REJECT
            writeControlLocked(
                output,
                writeLock,
                ControlMessage.Hello(
                    client = CLIENT_IDENTIFIER,
                    deviceName = deviceName,
                ),
            )
            writeControlLocked(
                output,
                writeLock,
                ControlMessage.Join(
                    clientId = clientId,
                    udpPort = localUdp,
                ),
            )

            val responseLine = readBoundedLine(input)
                ?: throw IOException("Publisher closed connection during handshake")
            val responseMsg = ProtocolCodec.decodeControl(responseLine)

            val accept = when (responseMsg) {
                is ControlMessage.JoinAccept -> responseMsg
                is ControlMessage.JoinReject -> {
                    throw NonRetriableProtocolFailure(responseMsg.code, responseMsg.message)
                }
                is ControlMessage.Error -> {
                    throw NonRetriableProtocolFailure(responseMsg.code, responseMsg.message)
                }
                else -> {
                    throw NonRetriableProtocolFailure(
                        "unexpected_message",
                        "Expected JOIN_ACCEPT, got ${responseMsg.javaClass.simpleName}",
                    )
                }
            }

            if (accept.udpPort != localUdp) {
                throw NonRetriableProtocolFailure(
                    "udp_port_mismatch",
                    "JOIN_ACCEPT echoed udp_port=${accept.udpPort}, expected $localUdp",
                )
            }

            val expectedStreamId = accept.streamId
            activeStreamId = expectedStreamId
            activePublisherName = accept.publisherName?.takeIf { it.isNotBlank() } ?: host
            lastError = ""
            jitterBuffer.reset()
            state = ListenerState.CONNECTED
            emitStatus()

            val lastPeerActivityMs = AtomicLong(System.currentTimeMillis())

            // 4. Start UDP media receiver thread filtering strictly by expectedStreamId
            udpReceiverThread = Thread(
                { runUdpMediaLoop(gen, sessionActive, udpSocket, expectedStreamId, lastPeerActivityMs) },
                "audiohub-listener-udp-$gen",
            ).apply {
                isDaemon = true
                start()
            }

            // 5. Start bidirectional HEARTBEAT sender thread
            heartbeatThread = Thread(
                { runHeartbeatLoop(gen, sessionActive, tcpSocket, output, writeLock) },
                "audiohub-listener-hb-$gen",
            ).apply {
                isDaemon = true
                start()
            }

            // 6. Control read loop enforcing 6.0 s peer silence timeout
            val pollSliceMs = minOf(250L, (connectionTimeoutMs / 3L).coerceAtLeast(30L)).toInt()
            tcpSocket.soTimeout = pollSliceMs

            while (isCurrentSession(gen) && sessionActive.get() && !tcpSocket.isClosed) {
                val line = try {
                    readBoundedLine(input)
                } catch (_: SocketTimeoutException) {
                    val silentMs = System.currentTimeMillis() - lastPeerActivityMs.get()
                    if (silentMs >= connectionTimeoutMs) {
                        throw SocketTimeoutException("Publisher silent for ${silentMs}ms")
                    }
                    continue
                } ?: throw IOException("Publisher closed TCP control connection")

                lastPeerActivityMs.set(System.currentTimeMillis())
                val msg = ProtocolCodec.decodeControl(line)
                when (msg) {
                    is ControlMessage.Heartbeat -> Unit
                    is ControlMessage.StreamStop -> {
                        val reason = msg.reason ?: "stopped"
                        AppLog.i(TAG, "Received STREAM_STOP: $reason")
                        lastStreamStopReason = reason
                        return
                    }
                    is ControlMessage.Error -> {
                        throw NonRetriableProtocolFailure(msg.code, msg.message)
                    }
                    else -> {
                        AppLog.d(TAG, "Ignoring unexpected control message: ${msg.javaClass.simpleName}")
                    }
                }
            }
        } finally {
            sessionActive.set(false)
            heartbeatThread?.interrupt()
            activeTcpSocket.compareAndSet(tcpSocket, null)
            activeUdpSocket.compareAndSet(udpSocket, null)
            runCatching { tcpSocket?.close() }
            runCatching { udpSocket?.close() }
            if (udpReceiverThread != null && udpReceiverThread !== Thread.currentThread()) {
                runCatching { udpReceiverThread.join(500L) }
            }
            if (heartbeatThread != null && heartbeatThread !== Thread.currentThread()) {
                runCatching { heartbeatThread.join(500L) }
            }
        }
    }

    private fun runUdpMediaLoop(
        gen: Long,
        sessionActive: AtomicBoolean,
        udpSocket: DatagramSocket,
        expectedStreamId: UUID,
        lastPeerActivityMs: AtomicLong,
    ) {
        val buf = ByteArray(ProtocolConstants.HEADER_SIZE + ProtocolConstants.PAYLOAD_BYTES + 64)
        while (isCurrentSession(gen) && sessionActive.get() && !udpSocket.isClosed) {
            val datagram = DatagramPacket(buf, buf.size)
            try {
                udpSocket.receive(datagram)
            } catch (_: SocketException) {
                break
            } catch (_: IOException) {
                continue
            }

            val packet = try {
                MediaPacket.decode(datagram.data, datagram.length)
            } catch (_: ProtocolException) {
                continue
            }

            if (packet.streamId != expectedStreamId) {
                continue
            }

            lastPeerActivityMs.set(System.currentTimeMillis())
            val accepted = runCatching {
                jitterBuffer.pushPacket(packet.sequence, packet.payload)
            }.getOrDefault(false)

            if (accepted) {
                packetsReceived.incrementAndGet()
                bytesReceived.addAndGet(packet.payload.size.toLong())
                if (state == ListenerState.CONNECTED) {
                    state = ListenerState.PLAYING
                    emitStatus()
                }
            }
        }
    }

    private fun runHeartbeatLoop(
        gen: Long,
        sessionActive: AtomicBoolean,
        tcpSocket: Socket,
        output: OutputStream,
        writeLock: Any,
    ) {
        var counter = 1L
        while (isCurrentSession(gen) && sessionActive.get() && !tcpSocket.isClosed && !Thread.currentThread().isInterrupted) {
            try {
                Thread.sleep(heartbeatIntervalMs)
            } catch (_: InterruptedException) {
                break
            }
            if (!isCurrentSession(gen) || !sessionActive.get() || tcpSocket.isClosed) {
                break
            }
            try {
                writeControlLocked(output, writeLock, ControlMessage.Heartbeat(counter = counter))
                counter++
            } catch (_: IOException) {
                runCatching { tcpSocket.close() }
                break
            }
        }
    }

    private fun writeControlLocked(output: OutputStream, writeLock: Any, msg: ControlMessage) {
        val wire = ProtocolCodec.encodeControl(msg)
        synchronized(writeLock) {
            output.write(wire)
            output.flush()
        }
    }

    private fun readBoundedLine(input: InputStream): String? {
        val buffer = ByteArrayOutputStream()
        while (true) {
            val b = input.read()
            if (b == -1) {
                return if (buffer.size() == 0) null else buffer.toString(StandardCharsets.UTF_8.name())
            }
            if (b == '\n'.code) {
                return buffer.toString(StandardCharsets.UTF_8.name())
            }
            buffer.write(b)
            if (buffer.size() > ProtocolConstants.MAX_CONTROL_LINE) {
                throw ControlProtocolException(
                    code = "line_too_long",
                    message = "Control line exceeds ${ProtocolConstants.MAX_CONTROL_LINE} bytes",
                )
            }
        }
    }

    private fun emitStatus() {
        onStateChanged?.let { callback ->
            runCatching { callback(status()) }
        }
    }
}