package com.audiohub.service

import com.audiohub.protocol.ControlMessage
import com.audiohub.protocol.DiscoveryMessage
import com.audiohub.protocol.MediaPacket
import com.audiohub.protocol.ProtocolCodec
import com.audiohub.protocol.ProtocolConstants
import org.junit.After
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.BufferedInputStream
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Socket
import java.nio.charset.StandardCharsets
import java.util.UUID
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

class PublisherEngineTest {

    private var engine: PublisherEngine? = null
    private val openSockets = mutableListOf<Socket>()
    private val openDatagramSockets = mutableListOf<DatagramSocket>()

    @After
    fun tearDown() {
        openSockets.forEach { runCatching { it.close() } }
        openSockets.clear()
        openDatagramSockets.forEach { runCatching { it.close() } }
        openDatagramSockets.clear()
        engine?.stop()
        engine = null
    }

    private fun startTestEngine(
        publisherName: String = "Pixel 7",
        maxListeners: Int = ProtocolConstants.MAX_LISTENERS,
        heartbeatIntervalMs: Long = 2_000L,
        connectionTimeoutMs: Long = 6_000L,
        byeBroadcastPort: Int = 0,
    ): PublisherEngine {
        val instance = PublisherEngine(
            publisherName = publisherName,
            bindHost = "127.0.0.1",
            tcpPort = 0,
            discoveryPort = 0,
            broadcastAddress = "127.0.0.1",
            byeBroadcastPortOverride = byeBroadcastPort,
            maxListeners = maxListeners,
            heartbeatIntervalMs = heartbeatIntervalMs,
            connectionTimeoutMs = connectionTimeoutMs,
        )
        instance.start()
        engine = instance
        return instance
    }

    private fun connectListener(
        tcpPort: Int,
        clientId: UUID = UUID.randomUUID(),
        clientName: String = "windows-listener",
        deviceName: String = "DESKTOP-TEST",
    ): Pair<Socket, DatagramSocket> {
        val udp = DatagramSocket(InetSocketAddress("127.0.0.1", 0)).apply {
            soTimeout = 2_000
        }
        openDatagramSockets.add(udp)

        val tcp = Socket().apply {
            soTimeout = 2_000
            connect(InetSocketAddress("127.0.0.1", tcpPort), 2_000)
        }
        openSockets.add(tcp)

        val out = tcp.getOutputStream()
        out.write(ProtocolCodec.encodeControl(ControlMessage.Hello(client = clientName, deviceName = deviceName)))
        out.write(ProtocolCodec.encodeControl(ControlMessage.Join(clientId = clientId, udpPort = udp.localPort)))
        out.flush()
        return tcp to udp
    }

    private fun readControlLine(input: InputStream): ControlMessage {
        val buffer = ByteArrayOutputStream()
        while (true) {
            val b = input.read()
            if (b == -1) {
                throw AssertionError("Unexpected EOF while waiting for control line")
            }
            if (b == '\n'.code) {
                break
            }
            buffer.write(b)
            if (buffer.size() > ProtocolConstants.MAX_CONTROL_LINE) {
                throw AssertionError("Control line exceeded max size")
            }
        }
        return ProtocolCodec.decodeControl(buffer.toString(StandardCharsets.UTF_8.name()))
    }

    @Test
    fun handshake_returnsJoinAcceptWithAudioFormatAndUpdatesListenerCount() {
        val srv = startTestEngine(publisherName = "Pixel 8 Pro")
        assertEquals(PublisherState.PUBLISHING, srv.status().state)
        assertEquals(0, srv.status().listenersCount)

        val clientId = UUID.randomUUID()
        val (tcp, udp) = connectListener(srv.tcpPort, clientId = clientId)
        val input = BufferedInputStream(tcp.getInputStream())

        val reply = readControlLine(input)
        assertTrue("Expected JoinAccept, got $reply", reply is ControlMessage.JoinAccept)
        val accept = reply as ControlMessage.JoinAccept
        assertEquals(ProtocolConstants.PROTOCOL_VERSION, accept.protocolVersion)
        assertEquals(srv.streamId, accept.streamId)
        assertEquals("Pixel 8 Pro", accept.publisherName)
        assertEquals(udp.localPort, accept.udpPort)
        assertEquals(ProtocolConstants.SAMPLE_RATE, accept.audio.sampleRate)
        assertEquals(ProtocolConstants.CHANNELS, accept.audio.channels)
        assertEquals(ProtocolConstants.SAMPLE_WIDTH, accept.audio.sampleWidth)
        assertEquals(ProtocolConstants.FRAME_MS, accept.audio.frameMs)
        assertEquals(ProtocolConstants.PAYLOAD_BYTES, accept.audio.payloadBytes)

        assertEquals(1, srv.status().listenersCount)
        assertEquals(clientId.toString(), srv.status().listeners.single().clientId)

        // Graceful LEAVE releases slot immediately
        tcp.getOutputStream().write(ProtocolCodec.encodeControl(ControlMessage.Leave))
        tcp.getOutputStream().flush()

        waitUntil(timeoutMs = 1_500) { srv.status().listenersCount == 0 }
        assertEquals(0, srv.status().listenersCount)
    }

    @Test
    fun listenerLimit_rejectsSixthListenerWithoutDisruptingActiveSessions() {
        val srv = startTestEngine(maxListeners = 5)
        val activeInputs = mutableListOf<BufferedInputStream>()

        repeat(5) { idx ->
            val (tcp, _) = connectListener(srv.tcpPort, deviceName = "PC-$idx")
            val input = BufferedInputStream(tcp.getInputStream())
            val msg = readControlLine(input)
            assertTrue(msg is ControlMessage.JoinAccept)
            activeInputs.add(input)
        }
        assertEquals(5, srv.status().listenersCount)

        // 6th listener must receive JOIN_REJECT with code listener_limit
        val (sixthTcp, _) = connectListener(srv.tcpPort, deviceName = "PC-6")
        val sixthInput = BufferedInputStream(sixthTcp.getInputStream())
        val reject = readControlLine(sixthInput)
        assertTrue("Expected JoinReject, got $reject", reject is ControlMessage.JoinReject)
        assertEquals("listener_limit", (reject as ControlMessage.JoinReject).code)
        assertEquals(-1, sixthInput.read())
        assertEquals(5, srv.status().listenersCount)
    }

    @Test
    fun staleListener_timesOutAfterSocketReadTimeoutAndFreesSlot() {
        val srv = startTestEngine(heartbeatIntervalMs = 100L, connectionTimeoutMs = 350L)
        val (tcp, _) = connectListener(srv.tcpPort)
        val input = BufferedInputStream(tcp.getInputStream())
        assertTrue(readControlLine(input) is ControlMessage.JoinAccept)
        assertEquals(1, srv.status().listenersCount)

        // Client does not send HEARTBEAT -> Publisher must reap slot after connectionTimeoutMs
        waitUntil(timeoutMs = 2_000) { srv.status().listenersCount == 0 }
        assertEquals(0, srv.status().listenersCount)
    }

    @Test
    fun silentListenerTimeoutWhileStreaming_notifiesStatusCallbackWithZeroListeners() {
        val latestCallbackStatus = AtomicReference<PublisherStatus?>(null)
        val instance = PublisherEngine(
            publisherName = "Pixel 7",
            bindHost = "127.0.0.1",
            tcpPort = 0,
            discoveryPort = 0,
            broadcastAddress = "127.0.0.1",
            heartbeatIntervalMs = 100L,
            connectionTimeoutMs = 250L,
            onStatusChanged = { snapshot -> latestCallbackStatus.set(snapshot) },
        )
        instance.start()
        engine = instance

        val (tcp, _) = connectListener(instance.tcpPort)
        val input = BufferedInputStream(tcp.getInputStream())
        assertTrue(readControlLine(input) is ControlMessage.JoinAccept)
        waitUntil(timeoutMs = 1_000) { latestCallbackStatus.get()?.listenersCount == 1 }

        // Simulate Wi-Fi drop (no TCP FIN, no HEARTBEAT) while media frames keep arriving
        val frame = ByteArray(ProtocolConstants.PAYLOAD_BYTES)
        repeat(45) {
            instance.enqueueFrame(frame)
            Thread.sleep(10L)
        }

        // Status callback used by AudioCaptureService notification & UI must report 0 listeners
        waitUntil(timeoutMs = 1_500) { latestCallbackStatus.get()?.listenersCount == 0 }
        assertEquals(0, latestCallbackStatus.get()?.listenersCount)
    }

    @Test
    fun reconnectingListenerFromSameIp_evictsStaleSessionAndKeepsCountAtOne() {
        val srv = startTestEngine(heartbeatIntervalMs = 150L, connectionTimeoutMs = 4_000L)

        val firstClientId = UUID.randomUUID()
        val (firstTcp, _) = connectListener(srv.tcpPort, clientId = firstClientId, deviceName = "WIN-1")
        val firstInput = BufferedInputStream(firstTcp.getInputStream())
        assertTrue(readControlLine(firstInput) is ControlMessage.JoinAccept)
        assertEquals(1, srv.status().listenersCount)

        // First listener stops sending HEARTBEAT without closing TCP socket -> becomes stale (> 1.5x heartbeat)
        Thread.sleep(320L)

        // Same host reconnects with a new clientId -> stale session from same peerIp must be evicted immediately
        val secondClientId = UUID.randomUUID()
        val (secondTcp, _) = connectListener(srv.tcpPort, clientId = secondClientId, deviceName = "WIN-1")
        val secondInput = BufferedInputStream(secondTcp.getInputStream())
        assertTrue(readControlLine(secondInput) is ControlMessage.JoinAccept)

        val currentStatus = srv.status()
        assertEquals(1, currentStatus.listenersCount)
        assertEquals(secondClientId.toString(), currentStatus.listeners.single().clientId)
    }

    @Test
    fun twoConcurrentHealthyListenersFromSameIp_areBothPreserved() {
        val srv = startTestEngine(heartbeatIntervalMs = 2_000L, connectionTimeoutMs = 6_000L)

        val firstClientId = UUID.randomUUID()
        val (firstTcp, _) = connectListener(srv.tcpPort, clientId = firstClientId, deviceName = "WIN-INSTANCE-1")
        assertTrue(readControlLine(BufferedInputStream(firstTcp.getInputStream())) is ControlMessage.JoinAccept)

        val secondClientId = UUID.randomUUID()
        val (secondTcp, _) = connectListener(srv.tcpPort, clientId = secondClientId, deviceName = "WIN-INSTANCE-2")
        assertTrue(readControlLine(BufferedInputStream(secondTcp.getInputStream())) is ControlMessage.JoinAccept)

        assertEquals(2, srv.status().listenersCount)
    }

    @Test
    fun stop_broadcastsStreamStopToAllListenersAndSendsByeDatagram() {
        val byeObserver = DatagramSocket(InetSocketAddress("127.0.0.1", 0)).apply {
            soTimeout = 2_000
        }
        openDatagramSockets.add(byeObserver)

        val srv = startTestEngine(byeBroadcastPort = byeObserver.localPort)
        val activeStreamId = srv.streamId
        assertNotNull(activeStreamId)

        val (tcp, _) = connectListener(srv.tcpPort)
        val input = BufferedInputStream(tcp.getInputStream())
        assertTrue(readControlLine(input) is ControlMessage.JoinAccept)
        assertEquals(1, srv.status().listenersCount)

        srv.stop()

        val stopMsg = readControlLine(input)
        assertTrue("Expected StreamStop, got $stopMsg", stopMsg is ControlMessage.StreamStop)
        assertEquals("publisher_stopped", (stopMsg as ControlMessage.StreamStop).reason)

        val byeBuf = ByteArray(ProtocolConstants.MAX_DISCOVERY_DATAGRAM)
        val byePacket = DatagramPacket(byeBuf, byeBuf.size)
        byeObserver.receive(byePacket)
        val decodedBye = ProtocolCodec.decodeDiscovery(byePacket.data, byePacket.length)
        assertTrue(decodedBye is DiscoveryMessage.Bye)
        assertEquals(activeStreamId, (decodedBye as DiscoveryMessage.Bye).streamId)
        assertEquals(PublisherState.IDLE, srv.status().state)
        assertEquals(0, srv.status().listenersCount)
    }

    @Test
    fun discoveryPingPong_respondsWithUnicastAnnounceContainingDeviceModelAndListeners() {
        val srv = startTestEngine(publisherName = "Pixel 7a")
        val (tcp, _) = connectListener(srv.tcpPort)
        val input = BufferedInputStream(tcp.getInputStream())
        assertTrue(readControlLine(input) is ControlMessage.JoinAccept)

        val probeSock = DatagramSocket(InetSocketAddress("127.0.0.1", 0)).apply {
            soTimeout = 2_000
        }
        openDatagramSockets.add(probeSock)

        val discoverWire = ProtocolCodec.encodeDiscovery(DiscoveryMessage.Discover(nonce = "probe1234"))
        probeSock.send(
            DatagramPacket(
                discoverWire,
                discoverWire.size,
                InetAddress.getByName("127.0.0.1"),
                srv.discoveryPort,
            ),
        )

        val replyBuf = ByteArray(ProtocolConstants.MAX_DISCOVERY_DATAGRAM)
        val replyPacket = DatagramPacket(replyBuf, replyBuf.size)
        probeSock.receive(replyPacket)

        val msg = ProtocolCodec.decodeDiscovery(replyPacket.data, replyPacket.length)
        assertTrue("Expected Announce, got $msg", msg is DiscoveryMessage.Announce)
        val announce = msg as DiscoveryMessage.Announce
        assertEquals("probe1234", announce.nonce)
        assertEquals(srv.streamId, announce.streamId)
        assertEquals("Pixel 7a", announce.publisherName)
        assertEquals("android", announce.platform)
        assertEquals(srv.tcpPort, announce.tcpPort)
        assertEquals(1, announce.listeners)
        assertEquals(ProtocolConstants.MAX_LISTENERS, announce.maxListeners)
    }

    @Test
    fun disconnectListener_sendsStreamStopAndClosesClientSocket() {
        val srv = startTestEngine(publisherName = "Pixel 7")
        val clientId = UUID.randomUUID()
        val (tcp, _) = connectListener(srv.tcpPort, clientId = clientId)
        val input = BufferedInputStream(tcp.getInputStream())
        assertTrue(readControlLine(input) is ControlMessage.JoinAccept)
        assertEquals(1, srv.status().listenersCount)

        // Explicitly disconnect/kick listener
        assertTrue(srv.disconnectListener(clientId.toString()))

        // Listener should receive STREAM_STOP and socket should be closed
        val msg = readControlLine(input)
        assertTrue("Expected StreamStop, got $msg", msg is ControlMessage.StreamStop)
        assertEquals("publisher_stopped", (msg as ControlMessage.StreamStop).reason)

        waitUntil(timeoutMs = 1_000) { srv.status().listenersCount == 0 }
        assertEquals(0, srv.status().listenersCount)
    }

    @Test
    fun enqueueFrame_deliversSequencedMediaPacketsViaDecoupledSenderThread() {
        val srv = startTestEngine()
        val (tcp, udp) = connectListener(srv.tcpPort)
        val input = BufferedInputStream(tcp.getInputStream())
        assertTrue(readControlLine(input) is ControlMessage.JoinAccept)

        val frame0 = ByteArray(ProtocolConstants.PAYLOAD_BYTES) { (it and 0xFF).toByte() }
        val frame1 = ByteArray(ProtocolConstants.PAYLOAD_BYTES) { ((it * 3) and 0xFF).toByte() }

        assertTrue(srv.enqueueFrame(frame0))
        assertTrue(srv.enqueueFrame(frame1))

        val recvBuf = ByteArray(1500)
        val pkt0 = DatagramPacket(recvBuf, recvBuf.size)
        udp.receive(pkt0)
        val decoded0 = MediaPacket.decode(pkt0.data, pkt0.length)
        assertEquals(srv.streamId, decoded0.streamId)
        assertEquals(0L, decoded0.sequence)
        assertEquals(0UL, decoded0.timestampSamples)
        assertArrayEquals(frame0, decoded0.payload)

        val pkt1 = DatagramPacket(recvBuf, recvBuf.size)
        udp.receive(pkt1)
        val decoded1 = MediaPacket.decode(pkt1.data, pkt1.length)
        assertEquals(1L, decoded1.sequence)
        assertEquals(240UL, decoded1.timestampSamples)
        assertArrayEquals(frame1, decoded1.payload)
    }

    @Test
    fun serializedStatusEmission_preventsOutOfOrderListenerCountRegressionOnDisconnect() {
        val activeCallbacks = AtomicInteger(0)
        val maxConcurrentCallbacks = AtomicInteger(0)
        val latestStatus = AtomicReference<PublisherStatus?>(null)
        val delayedFirstConnect = java.util.concurrent.atomic.AtomicBoolean(false)

        val instance = PublisherEngine(
            publisherName = "Pixel 7",
            bindHost = "127.0.0.1",
            tcpPort = 0,
            discoveryPort = 0,
            broadcastAddress = "127.0.0.1",
            heartbeatIntervalMs = 100L,
            connectionTimeoutMs = 250L,
            onStatusChanged = { snapshot ->
                val concurrency = activeCallbacks.incrementAndGet()
                maxConcurrentCallbacks.updateAndGet { prev -> maxOf(prev, concurrency) }
                try {
                    if (snapshot.listenersCount == 1 && delayedFirstConnect.compareAndSet(false, true)) {
                        Thread.sleep(60L)
                    }
                    latestStatus.set(snapshot)
                } finally {
                    activeCallbacks.decrementAndGet()
                }
            },
        )
        instance.start()
        engine = instance

        val (tcp, _) = connectListener(instance.tcpPort)
        val input = BufferedInputStream(tcp.getInputStream())
        assertTrue(readControlLine(input) is ControlMessage.JoinAccept)

        // Immediately send LEAVE so client teardown and media-sender reaping race with connect callback
        tcp.getOutputStream().write(ProtocolCodec.encodeControl(ControlMessage.Leave))
        tcp.getOutputStream().flush()

        waitUntil(timeoutMs = 1_500) {
            instance.status().listenersCount == 0 && latestStatus.get()?.listenersCount == 0
        }
        assertEquals(1, maxConcurrentCallbacks.get())
        assertEquals(0, latestStatus.get()?.listenersCount)
    }

    private fun waitUntil(timeoutMs: Long, condition: () -> Boolean) {
        val deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMs)
        while (System.nanoTime() < deadline) {
            if (condition()) {
                return
            }
            Thread.sleep(20L)
        }
        assertTrue("Condition not met within ${timeoutMs}ms", condition())
    }
}