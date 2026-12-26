package com.audiohub.service

import android.os.Build
import com.audiohub.logging.AppLog
import com.audiohub.protocol.ControlMessage
import com.audiohub.protocol.ControlProtocolException
import com.audiohub.protocol.DiscoveryMessage
import com.audiohub.protocol.DiscoveryProtocolException
import com.audiohub.protocol.MediaPacket
import com.audiohub.protocol.ProtocolCodec
import com.audiohub.protocol.ProtocolConstants
import java.io.BufferedInputStream
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.net.ServerSocket
import java.net.Socket
import java.net.SocketException
import java.net.SocketTimeoutException
import java.nio.charset.StandardCharsets
import java.util.Collections
import java.util.UUID
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

/** Broadcast lifecycle states defined by AudioHub Protocol v1.0. */
enum class PublisherState {
    IDLE,
    STARTING,
    PUBLISHING,
    STOPPING,
    ERROR,
}

/** Snapshot describing a currently connected Listener session. */
data class ConnectedListenerInfo(
    val clientId: String,
    val peerIp: String,
    val udpPort: Int,
    val client: String?,
    val deviceName: String?,
    val connectedAtMs: Long,
    val lastSeenMs: Long,
)

/** Thread-safe point-in-time Publisher status snapshot for UI observation. */
data class PublisherStatus(
    val state: PublisherState,
    val streamId: String?,
    val publisherName: String,
    val localIp: String,
    val tcpPort: Int,
    val discoveryPort: Int,
    val listenersCount: Int,
    val maxListeners: Int,
    val listeners: List<ConnectedListenerInfo>,
    val packetsSent: Long,
    val bytesSent: Long,
    val droppedQueueFrames: Long,
    val lastError: String,
)

/**
 * Pure-JVM network core for the Android AudioHub Publisher.
 *
 * Manages:
 * - TCP control server (`45800`) with per-client reader threads (`soTimeout = 6000 ms`) and
 *   periodic `HEARTBEAT` transmissions (`2000 ms`).
 * - Bounded frame queue (`ArrayBlockingQueue`) decoupling real-time `AudioRecord` capture from
 *   blocking network I/O via a dedicated UDP media sender thread.
 * - Ping-Pong LAN discovery responder on UDP `45801` (`DISCOVER` -> unicast `ANNOUNCE`, and
 *   one-shot broadcast `BYE` on stop).
 */
class PublisherEngine(
    publisherName: String = resolveDefaultDeviceName(),
    private val bindHost: String = "0.0.0.0",
    tcpPort: Int = ProtocolConstants.DEFAULT_CONTROL_PORT,
    discoveryPort: Int = ProtocolConstants.DISCOVERY_PORT,
    private val broadcastAddress: String = "255.255.255.255",
    private val byeBroadcastPortOverride: Int? = null,
    private val maxListeners: Int = ProtocolConstants.MAX_LISTENERS,
    private val heartbeatIntervalMs: Long = ProtocolConstants.HEARTBEAT_INTERVAL_MS,
    private val connectionTimeoutMs: Long = ProtocolConstants.CONNECTION_TIMEOUT_MS,
    queueCapacityFrames: Int = 64,
    private val onStatusChanged: ((PublisherStatus) -> Unit)? = null,
) {
    companion object {
        private const val TAG = "PublisherEngine"

        fun resolveDefaultDeviceName(): String {
            val model = runCatching { Build.MODEL }.getOrNull()?.trim().orEmpty()
            return if (model.isNotEmpty() && !model.equals("unknown", ignoreCase = true)) {
                model
            } else {
                "Android Device"
            }
        }
    }

    private data class ClientSession(
        val clientId: String,
        val peerIp: String,
        val udpPort: Int,
        val client: String?,
        val deviceName: String?,
        val socket: Socket,
        val output: OutputStream,
        val writeLock: Any = Any(),
        val connectedAtMs: Long,
        @Volatile var lastSeenMs: Long,
        val closed: AtomicBoolean = AtomicBoolean(false),
        val inetAddress: InetAddress = InetAddress.getByName(peerIp),
    )

    private val configuredTcpPort: Int = tcpPort
    private val configuredDiscoveryPort: Int = discoveryPort
    private val stateLock = Any()
    private val statusEmitLock = Any()
    private val running = AtomicBoolean(false)

    @Volatile
    private var state: PublisherState = PublisherState.IDLE

    @Volatile
    private var activeStreamId: UUID? = null

    @Volatile
    private var currentPublisherName: String = publisherName.trim().ifEmpty { "Android Device" }

    @Volatile
    private var boundTcpPort: Int = configuredTcpPort

    @Volatile
    private var boundDiscoveryPort: Int = configuredDiscoveryPort

    @Volatile
    private var lastError: String = ""

    private val sessions = ConcurrentHashMap<String, ClientSession>()
    private val frameQueue = ArrayBlockingQueue<ByteArray>(queueCapacityFrames.coerceAtLeast(4))

    private val sequenceCounter = AtomicLong(0L)
    private var timestampSamples: ULong = 0UL
    private val packetsSent = AtomicLong(0L)
    private val bytesSent = AtomicLong(0L)
    private val droppedQueueFrames = AtomicLong(0L)

    @Volatile
    private var tcpServerSocket: ServerSocket? = null

    @Volatile
    private var discoverySocket: DatagramSocket? = null

    @Volatile
    private var mediaSocket: DatagramSocket? = null

    private var tcpAcceptThread: Thread? = null
    private var discoveryThread: Thread? = null
    private var mediaSenderThread: Thread? = null

    val streamId: UUID?
        get() = activeStreamId

    val tcpPort: Int
        get() = boundTcpPort

    val discoveryPort: Int
        get() = boundDiscoveryPort

    fun setPublisherName(name: String) {
        val clean = name.trim()
        if (clean.isNotEmpty()) {
            currentPublisherName = clean
            emitStatus()
        }
    }

    fun status(): PublisherStatus {
        val now = System.currentTimeMillis()
        val listenerList = sessions.keys.mapNotNull { key ->
            val s = sessions[key] ?: return@mapNotNull null
            if (s.closed.get() || (now - s.lastSeenMs) > connectionTimeoutMs) {
                return@mapNotNull null
            }
            ConnectedListenerInfo(
                clientId = s.clientId,
                peerIp = s.peerIp,
                udpPort = s.udpPort,
                client = s.client,
                deviceName = s.deviceName,
                connectedAtMs = s.connectedAtMs,
                lastSeenMs = s.lastSeenMs.coerceAtMost(now),
            )
        }.sortedBy { it.connectedAtMs }

        return PublisherStatus(
            state = state,
            streamId = activeStreamId?.toString(),
            publisherName = currentPublisherName,
            localIp = NetworkUtils.getLocalWifiIpv4(),
            tcpPort = boundTcpPort,
            discoveryPort = boundDiscoveryPort,
            listenersCount = listenerList.size,
            maxListeners = maxListeners,
            listeners = listenerList,
            packetsSent = packetsSent.get(),
            bytesSent = bytesSent.get(),
            droppedQueueFrames = droppedQueueFrames.get(),
            lastError = lastError,
        )
    }

    /**
     * Binds TCP control (`45800`), UDP discovery (`45801`), and UDP media sockets and starts
     * background worker threads.
     */
    fun start() {
        synchronized(stateLock) {
            if (running.get()) {
                return
            }
            state = PublisherState.STARTING
            lastError = ""
        }
        emitStatus()

        var serverSock: ServerSocket? = null
        var discSock: DatagramSocket? = null
        var udpMediaSock: DatagramSocket? = null

        try {
            val bindAddr = InetAddress.getByName(bindHost)

            serverSock = ServerSocket().apply {
                reuseAddress = true
                bind(InetSocketAddress(bindAddr, configuredTcpPort))
            }

            discSock = DatagramSocket(null).apply {
                reuseAddress = true
                broadcast = true
                bind(InetSocketAddress(bindAddr, configuredDiscoveryPort))
            }

            udpMediaSock = DatagramSocket(null).apply {
                reuseAddress = true
                broadcast = true
                bind(InetSocketAddress(bindAddr, 0))
            }

            val newStreamId = UUID.randomUUID()
            synchronized(stateLock) {
                activeStreamId = newStreamId
                boundTcpPort = serverSock.localPort
                boundDiscoveryPort = discSock.localPort
                tcpServerSocket = serverSock
                discoverySocket = discSock
                mediaSocket = udpMediaSock
                sessions.clear()
                frameQueue.clear()
                sequenceCounter.set(0L)
                timestampSamples = 0UL
                packetsSent.set(0L)
                bytesSent.set(0L)
                droppedQueueFrames.set(0L)
                running.set(true)
                state = PublisherState.PUBLISHING
            }

            tcpAcceptThread = Thread({ runTcpAcceptLoop(serverSock) }, "audiohub-pub-tcp-accept").apply {
                isDaemon = true
                start()
            }
            discoveryThread = Thread({ runDiscoveryLoop(discSock) }, "audiohub-pub-discovery").apply {
                isDaemon = true
                start()
            }
            mediaSenderThread = Thread({ runMediaSenderLoop(udpMediaSock) }, "audiohub-pub-udp-sender").apply {
                isDaemon = true
                start()
            }

            AppLog.i(
                TAG,
                "Publisher started: streamId=$newStreamId tcpPort=$boundTcpPort discoveryPort=$boundDiscoveryPort",
            )
            emitStatus()
        } catch (t: Throwable) {
            running.set(false)
            runCatching { serverSock?.close() }
            runCatching { discSock?.close() }
            runCatching { udpMediaSock?.close() }
            synchronized(stateLock) {
                activeStreamId = null
                tcpServerSocket = null
                discoverySocket = null
                mediaSocket = null
                state = PublisherState.ERROR
                lastError = t.message ?: t.javaClass.simpleName
            }
            emitStatus()
            throw t
        }
    }

    /**
     * Stops broadcasting: sends `STREAM_STOP` to all connected listeners, emits one-shot `BYE`
     * broadcast on discovery port, closes all sockets, and joins worker threads.
     */
    fun stop() {
        val currentServerSock: ServerSocket?
        val currentDiscSock: DatagramSocket?
        val currentMediaSock: DatagramSocket?
        val departingStreamId: UUID?
        val activeSessions: List<ClientSession>

        synchronized(stateLock) {
            if (!running.getAndSet(false) && state == PublisherState.IDLE) {
                return
            }
            state = PublisherState.STOPPING
            currentServerSock = tcpServerSocket
            currentDiscSock = discoverySocket
            currentMediaSock = mediaSocket
            departingStreamId = activeStreamId
            val drained = ArrayList<ClientSession>(sessions.size)
            for (key in sessions.keys.toList()) {
                sessions.remove(key)?.let { drained.add(it) }
            }
            activeSessions = drained
            frameQueue.clear()
        }
        emitStatus()

        runCatching { currentServerSock?.close() }

        // Notify all connected listeners with STREAM_STOP before closing their TCP sockets
        val stopWire = ProtocolCodec.encodeControl(ControlMessage.StreamStop(reason = "publisher_stopped"))
        for (session in activeSessions) {
            sendControlBytes(session, stopWire)
            closeSessionSocket(session)
        }

        // Send one-shot BYE broadcast datagram so active LAN listeners immediately remove this entry
        if (departingStreamId != null && currentMediaSock != null && !currentMediaSock.isClosed) {
            val targetByePort = byeBroadcastPortOverride ?: configuredDiscoveryPort
            if (targetByePort > 0) {
                val byeBytes = ProtocolCodec.encodeDiscovery(DiscoveryMessage.Bye(streamId = departingStreamId))
                for (targetAddr in resolveByeTargets()) {
                    runCatching {
                        currentMediaSock.send(DatagramPacket(byeBytes, byeBytes.size, targetAddr, targetByePort))
                    }
                }
            }
        }

        runCatching { currentDiscSock?.close() }
        runCatching { currentMediaSock?.close() }

        joinQuietly(tcpAcceptThread)
        joinQuietly(discoveryThread)
        joinQuietly(mediaSenderThread)

        synchronized(stateLock) {
            tcpAcceptThread = null
            discoveryThread = null
            mediaSenderThread = null
            tcpServerSocket = null
            discoverySocket = null
            mediaSocket = null
            activeStreamId = null
            boundTcpPort = configuredTcpPort
            boundDiscoveryPort = configuredDiscoveryPort
            state = PublisherState.IDLE
        }
        AppLog.i(TAG, "Publisher stopped cleanly")
        emitStatus()
    }

    /**
     * Explicitly disconnects/kicks a connected listener by its client ID.
     * Sends `STREAM_STOP` over TCP and closes the client socket to free the listener slot.
     */
    fun disconnectListener(clientId: String): Boolean {
        val cleanId = clientId.trim()
        if (cleanId.isEmpty()) {
            return false
        }
        val session = sessions.remove(cleanId) ?: return false
        val stopWire = ProtocolCodec.encodeControl(ControlMessage.StreamStop(reason = "publisher_kicked"))
        Thread({
            try {
                sendControlBytes(session, stopWire)
                Thread.sleep(75L)
            } catch (_: InterruptedException) {
                // Ignore
            } finally {
                closeSessionSocket(session)
            }
        }, "audiohub-pub-kick-$cleanId").apply {
            isDaemon = true
            start()
        }
        emitStatus()
        AppLog.i(TAG, "Explicitly kicked/disconnected listener: $cleanId")
        return true
    }

    /**
     * Enqueues a captured 5 ms PCM frame (`960` bytes) for asynchronous UDP transmission.
     *
     * Never blocks the caller: if the bounded queue is full, drops the oldest queued frame so the
     * `AudioRecord` capture loop is never stalled by slow network I/O.
     */
    fun enqueueFrame(pcmFrame: ByteArray): Boolean {
        if (!running.get() || state != PublisherState.PUBLISHING) {
            return false
        }
        require(pcmFrame.size in 1..ProtocolConstants.PAYLOAD_BYTES && pcmFrame.size % ProtocolConstants.BYTES_PER_SAMPLE == 0) {
            "Invalid PCM frame length: ${pcmFrame.size}"
        }
        val copy = pcmFrame.copyOf()
        while (!frameQueue.offer(copy)) {
            if (frameQueue.poll() != null) {
                droppedQueueFrames.incrementAndGet()
            }
        }
        return true
    }

    private fun runTcpAcceptLoop(serverSock: ServerSocket) {
        while (running.get() && !serverSock.isClosed) {
            val clientSocket = try {
                serverSock.accept()
            } catch (_: SocketException) {
                break
            } catch (e: IOException) {
                if (running.get()) {
                    AppLog.w(TAG, "TCP accept error: ${e.message}")
                }
                continue
            }

            if (!running.get()) {
                runCatching { clientSocket.close() }
                break
            }

            Thread({ handleClientConnection(clientSocket) }, "audiohub-pub-client-${clientSocket.port}").apply {
                isDaemon = true
                start()
            }
        }
    }

    private fun handleClientConnection(socket: Socket) {
        val peerIp = socket.inetAddress?.hostAddress ?: "127.0.0.1"
        var session: ClientSession? = null
        var heartbeatThread: Thread? = null

        try {
            socket.tcpNoDelay = true
            socket.soTimeout = connectionTimeoutMs.toInt().coerceAtLeast(100)
            val input = BufferedInputStream(socket.getInputStream())
            val output = socket.getOutputStream()

            // 1. Expect HELLO
            val helloLine = readBoundedLine(input) ?: return
            val helloMsg = ProtocolCodec.decodeControl(helloLine)
            if (helloMsg !is ControlMessage.Hello) {
                writeRawControl(output, ControlMessage.Error("unexpected_message", "Expected HELLO first"))
                return
            }

            // 2. Expect JOIN
            val joinLine = readBoundedLine(input) ?: return
            val joinMsg = ProtocolCodec.decodeControl(joinLine)
            if (joinMsg !is ControlMessage.Join) {
                writeRawControl(output, ControlMessage.Error("unexpected_message", "Expected JOIN after HELLO"))
                return
            }

            val clientIdStr = joinMsg.clientId.toString()
            val udpPort = joinMsg.udpPort
            val now = System.currentTimeMillis()
            val currentStreamId = activeStreamId

            if (!running.get() || state != PublisherState.PUBLISHING || currentStreamId == null) {
                writeRawControl(
                    output,
                    ControlMessage.JoinReject(code = "not_publishing", message = "Publisher is not active"),
                )
                return
            }

            val evictedSessions = mutableListOf<ClientSession>()
            var rejected = false
            val stalePeerThresholdMs = (heartbeatIntervalMs * 3L) / 2L
            synchronized(stateLock) {
                reapStaleSessions(now)
                sessions.remove(clientIdStr)?.let { evictedSessions.add(it) }

                // Evict stale prior session from the same peer IP (e.g., rapid reconnect after Wi-Fi blip)
                for (key in sessions.keys.toList()) {
                    val existing = sessions[key] ?: continue
                    if (existing.peerIp == peerIp && (now - existing.lastSeenMs) > stalePeerThresholdMs) {
                        if (sessions.remove(key, existing)) {
                            evictedSessions.add(existing)
                        }
                    }
                }

                if (sessions.size >= maxListeners) {
                    rejected = true
                } else {
                    val created = ClientSession(
                        clientId = clientIdStr,
                        peerIp = peerIp,
                        udpPort = udpPort,
                        client = helloMsg.client,
                        deviceName = helloMsg.deviceName,
                        socket = socket,
                        output = output,
                        connectedAtMs = now,
                        lastSeenMs = now,
                    )
                    sessions[clientIdStr] = created
                    session = created
                }
            }

            for (evicted in evictedSessions) {
                closeSessionSocket(evicted)
            }

            if (rejected || session == null) {
                if (evictedSessions.isNotEmpty()) {
                    emitStatus()
                }
                writeRawControl(
                    output,
                    ControlMessage.JoinReject(
                        code = "listener_limit",
                        message = "Maximum $maxListeners listeners reached",
                    ),
                )
                return
            }

            val activeSession = session!!
            val acceptBytes = ProtocolCodec.encodeControl(
                ControlMessage.JoinAccept(
                    streamId = currentStreamId,
                    publisherName = currentPublisherName,
                    udpPort = udpPort,
                ),
            )
            if (!sendControlBytes(activeSession, acceptBytes)) {
                return
            }
            emitStatus()

            // Start bidirectional HEARTBEAT sender thread for this listener
            heartbeatThread = Thread(
                { runClientHeartbeatLoop(activeSession) },
                "audiohub-pub-hb-${clientIdStr.take(8)}",
            ).apply {
                isDaemon = true
                start()
            }

            // Read incoming HEARTBEAT / LEAVE lines until timeout (6.0 s), EOF, or LEAVE
            while (running.get() && !activeSession.closed.get()) {
                val line = readBoundedLine(input) ?: break
                val msg = ProtocolCodec.decodeControl(line)
                when (msg) {
                    is ControlMessage.Heartbeat -> {
                        activeSession.lastSeenMs = System.currentTimeMillis()
                    }
                    is ControlMessage.Leave -> {
                        AppLog.i(TAG, "Listener $clientIdStr sent LEAVE")
                        break
                    }
                    is ControlMessage.Error -> {
                        AppLog.w(TAG, "Listener $clientIdStr reported error: ${msg.code} (${msg.message})")
                        break
                    }
                    else -> {
                        sendControlBytes(
                            activeSession,
                            ProtocolCodec.encodeControl(
                                ControlMessage.Error("unexpected_message", "Unsupported control message"),
                            ),
                        )
                        break
                    }
                }
            }
        } catch (e: ControlProtocolException) {
            runCatching {
                writeRawControl(socket.getOutputStream(), ControlMessage.Error(e.code, e.message ?: "Protocol error"))
            }
        } catch (_: SocketTimeoutException) {
            AppLog.w(TAG, "Listener $peerIp timed out after ${connectionTimeoutMs}ms without HEARTBEAT")
        } catch (_: IOException) {
            // Peer disconnected or socket closed during shutdown
        } finally {
            heartbeatThread?.interrupt()
            session?.let { activeSession ->
                closeSessionSocket(activeSession)
                val removed = sessions.remove(activeSession.clientId, activeSession)
                if (removed) {
                    emitStatus()
                }
            } ?: runCatching { socket.close() }
        }
    }

    private fun runClientHeartbeatLoop(session: ClientSession) {
        var counter = 1L
        while (running.get() && !session.closed.get() && !Thread.currentThread().isInterrupted) {
            try {
                Thread.sleep(heartbeatIntervalMs)
            } catch (_: InterruptedException) {
                break
            }
            if (!running.get() || session.closed.get()) {
                break
            }
            val hbWire = ProtocolCodec.encodeControl(ControlMessage.Heartbeat(counter = counter))
            if (!sendControlBytes(session, hbWire)) {
                break
            }
            counter++
        }
    }

    private fun runDiscoveryLoop(discSock: DatagramSocket) {
        val buf = ByteArray(ProtocolConstants.MAX_DISCOVERY_DATAGRAM + 64)
        while (running.get() && !discSock.isClosed) {
            val packet = DatagramPacket(buf, buf.size)
            try {
                discSock.receive(packet)
            } catch (_: SocketException) {
                break
            } catch (_: IOException) {
                continue
            }

            if (!running.get() || state != PublisherState.PUBLISHING) {
                continue
            }
            val currentStreamId = activeStreamId ?: continue

            val msg = try {
                ProtocolCodec.decodeDiscovery(packet.data, packet.length)
            } catch (_: DiscoveryProtocolException) {
                continue
            }

            if (msg !is DiscoveryMessage.Discover) {
                continue
            }

            try {
                val now = System.currentTimeMillis()
                val liveListeners = sessions.keys.count { key ->
                    val s = sessions[key]
                    s != null && !s.closed.get() && (now - s.lastSeenMs) <= connectionTimeoutMs
                }
                val announce = DiscoveryMessage.Announce(
                    nonce = msg.nonce,
                    streamId = currentStreamId,
                    publisherName = currentPublisherName,
                    platform = "android",
                    tcpPort = boundTcpPort,
                    listeners = liveListeners,
                    maxListeners = maxListeners,
                )
                val wire = ProtocolCodec.encodeDiscovery(announce)
                val reply = DatagramPacket(wire, wire.size, packet.address, packet.port)
                discSock.send(reply)
            } catch (_: IOException) {
                // Ignore transient UDP reply failures
            }
        }
    }

    private fun runMediaSenderLoop(udpMediaSock: DatagramSocket) {
        while (running.get() && !udpMediaSock.isClosed) {
            if (reapStaleSessions()) {
                emitStatus()
            }

            val frame = try {
                frameQueue.poll(50L, TimeUnit.MILLISECONDS)
            } catch (_: InterruptedException) {
                break
            } ?: continue

            if (!running.get() || state != PublisherState.PUBLISHING) {
                continue
            }
            val currentStreamId = activeStreamId ?: continue

            val seq = sequenceCounter.getAndUpdate { prev -> (prev + 1L) and ProtocolConstants.MAX_UINT32 }
            val ts = timestampSamples
            val samplesInFrame = (frame.size / ProtocolConstants.BYTES_PER_SAMPLE).toULong()
            timestampSamples = ts + samplesInFrame

            val activeSessions = sessions.keys.mapNotNull { sessions[it] }
            if (activeSessions.isEmpty()) {
                continue
            }

            val datagramBytes = MediaPacket(
                streamId = currentStreamId,
                sequence = seq,
                timestampSamples = ts,
                payload = frame,
            ).encode()

            var sentCount = 0L
            for (session in activeSessions) {
                if (session.closed.get()) {
                    continue
                }
                try {
                    udpMediaSock.send(DatagramPacket(datagramBytes, datagramBytes.size, session.inetAddress, session.udpPort))
                    sentCount++
                } catch (_: IOException) {
                    // Never allow a single unreachable listener to disrupt other listeners or capture
                }
            }

            if (sentCount > 0L) {
                packetsSent.addAndGet(sentCount)
                bytesSent.addAndGet(sentCount * frame.size.toLong())
            }
        }
    }

    private fun reapStaleSessions(now: Long = System.currentTimeMillis()): Boolean {
        var anyRemoved = false
        for (key in sessions.keys.toList()) {
            val session = sessions[key] ?: continue
            if (session.closed.get() || (now - session.lastSeenMs) > connectionTimeoutMs) {
                if (sessions.remove(key, session)) {
                    closeSessionSocket(session)
                    anyRemoved = true
                }
            }
        }
        return anyRemoved
    }

    private fun resolveByeTargets(): List<InetAddress> {
        val targets = LinkedHashSet<InetAddress>()
        runCatching { InetAddress.getByName(broadcastAddress) }.getOrNull()?.let { targets.add(it) }
        if (broadcastAddress == "255.255.255.255") {
            val interfaces = runCatching { NetworkInterface.getNetworkInterfaces() }.getOrNull()
            if (interfaces != null) {
                for (nif in Collections.list(interfaces)) {
                    val isUp = runCatching { nif.isUp }.getOrDefault(false)
                    val isLoopback = runCatching { nif.isLoopback }.getOrDefault(false)
                    if (!isUp || isLoopback) {
                        continue
                    }
                    for (ifaceAddr in nif.interfaceAddresses) {
                        ifaceAddr.broadcast?.let { targets.add(it) }
                    }
                }
            }
        }
        return targets.toList()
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

    private fun writeRawControl(output: OutputStream, msg: ControlMessage) {
        val wire = ProtocolCodec.encodeControl(msg)
        output.write(wire)
        output.flush()
    }

    private fun sendControlBytes(session: ClientSession, wire: ByteArray): Boolean {
        if (session.closed.get()) {
            return false
        }
        return try {
            synchronized(session.writeLock) {
                if (session.closed.get() || session.socket.isClosed) {
                    return false
                }
                session.output.write(wire)
                session.output.flush()
            }
            true
        } catch (_: IOException) {
            closeSessionSocket(session)
            false
        }
    }

    private fun closeSessionSocket(session: ClientSession) {
        if (session.closed.compareAndSet(false, true)) {
            runCatching { session.socket.close() }
        }
    }

    private fun joinQuietly(thread: Thread?) {
        if (thread != null && thread !== Thread.currentThread()) {
            runCatching { thread.join(1_000L) }
        }
    }

    private fun emitStatus() {
        onStatusChanged?.let { callback ->
            synchronized(statusEmitLock) {
                runCatching { callback(status()) }
            }
        }
    }
}