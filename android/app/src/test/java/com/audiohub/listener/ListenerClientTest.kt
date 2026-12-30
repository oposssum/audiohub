package com.audiohub.listener

import com.audiohub.protocol.ControlMessage
import com.audiohub.protocol.DiscoveryMessage
import com.audiohub.protocol.MediaPacket
import com.audiohub.protocol.ProtocolCodec
import com.audiohub.protocol.ProtocolConstants
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.BufferedReader
import java.io.InputStreamReader
import java.io.OutputStream
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.nio.charset.StandardCharsets
import java.util.UUID
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

class ListenerClientTest {

    private class MockPublisherServer(
        val streamId: UUID = UUID.randomUUID(),
        val publisherName: String = "DESKTOP-TEST",
        val platform: String = "windows",
        val rejectCode: String? = null,
        val rejectMessage: String = "Maximum 5 listeners reached",
    ) {
        private val serverSocket = ServerSocket().apply {
            reuseAddress = true
            bind(InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0))
        }
        private val udpSenderSocket = DatagramSocket(0, InetAddress.getByName("127.0.0.1"))

        val tcpPort: Int get() = serverSocket.localPort
        val receivedMessages = CopyOnWriteArrayList<ControlMessage>()
        val handshakeLatch = CountDownLatch(1)
        val leaveLatch = CountDownLatch(1)
        val connectionCount = CopyOnWriteArrayList<Int>()

        @Volatile
        var listenerUdpPort: Int = -1
            private set

        @Volatile
        private var activeClientSocket: Socket? = null

        @Volatile
        private var activeClientOutput: OutputStream? = null

        private val running = AtomicBoolean(true)
        private var acceptThread: Thread? = null

        fun start() {
            acceptThread = Thread({
                var connIndex = 0
                while (running.get() && !serverSocket.isClosed) {
                    val sock = try {
                        serverSocket.accept()
                    } catch (_: Exception) {
                        break
                    }
                    connIndex++
                    connectionCount.add(connIndex)
                    activeClientSocket = sock
                    Thread({ handleClient(sock) }, "mock-pub-client-$connIndex").apply {
                        isDaemon = true
                        start()
                    }
                }
            }, "mock-pub-accept").apply {
                isDaemon = true
                start()
            }
        }

        private fun handleClient(sock: Socket) {
            try {
                val reader = BufferedReader(InputStreamReader(sock.getInputStream(), StandardCharsets.UTF_8))
                val output = sock.getOutputStream()
                activeClientOutput = output

                val helloLine = reader.readLine() ?: return
                receivedMessages.add(ProtocolCodec.decodeControl(helloLine))

                val joinLine = reader.readLine() ?: return
                val joinMsg = ProtocolCodec.decodeControl(joinLine) as ControlMessage.Join
                receivedMessages.add(joinMsg)
                listenerUdpPort = joinMsg.udpPort

                if (rejectCode != null) {
                    output.write(ProtocolCodec.encodeControl(ControlMessage.JoinReject(rejectCode, rejectMessage)))
                    output.flush()
                    handshakeLatch.countDown()
                    sock.close()
                    return
                }

                output.write(
                    ProtocolCodec.encodeControl(
                        ControlMessage.JoinAccept(
                            streamId = streamId,
                            publisherName = publisherName,
                            udpPort = joinMsg.udpPort,
                        ),
                    ),
                )
                output.flush()
                handshakeLatch.countDown()

                while (running.get() && !sock.isClosed) {
                    val line = reader.readLine() ?: break
                    val msg = ProtocolCodec.decodeControl(line)
                    receivedMessages.add(msg)
                    if (msg is ControlMessage.Leave) {
                        leaveLatch.countDown()
                        break
                    }
                }
            } catch (_: Exception) {
                // Socket closed
            }
        }

        fun sendStreamStop(reason: String = "publisher_stopped") {
            val out = activeClientOutput ?: return
            synchronized(out) {
                out.write(ProtocolCodec.encodeControl(ControlMessage.StreamStop(reason)))
                out.flush()
            }
        }

        fun sendHeartbeat(counter: Long) {
            val out = activeClientOutput ?: return
            synchronized(out) {
                out.write(ProtocolCodec.encodeControl(ControlMessage.Heartbeat(counter)))
                out.flush()
            }
        }

        fun sendMediaFrame(sequence: Long, overrideStreamId: UUID = streamId) {
            val port = listenerUdpPort
            check(port > 0) { "Listener UDP port not registered yet" }
            val payload = ByteArray(ProtocolConstants.PAYLOAD_BYTES) { (sequence and 0xFF).toByte() }
            val packet = MediaPacket(
                streamId = overrideStreamId,
                sequence = sequence,
                timestampSamples = (sequence * ProtocolConstants.SAMPLES_PER_FRAME.toLong()).toULong(),
                payload = payload,
            ).encode()
            udpSenderSocket.send(DatagramPacket(packet, packet.size, InetAddress.getByName("127.0.0.1"), port))
        }

        fun sendRawUdp(bytes: ByteArray) {
            val port = listenerUdpPort
            check(port > 0) { "Listener UDP port not registered yet" }
            udpSenderSocket.send(DatagramPacket(bytes, bytes.size, InetAddress.getByName("127.0.0.1"), port))
        }

        fun closeCurrentClientSocket() {
            runCatching { activeClientSocket?.close() }
        }

        fun stop() {
            running.set(false)
            runCatching { activeClientSocket?.close() }
            runCatching { serverSocket.close() }
            runCatching { udpSenderSocket.close() }
            acceptThread?.join(500L)
        }
    }

    @Test
    fun lanDiscoveryFiltersByNonceAndHandlesBye() {
        val responderSocket = DatagramSocket(0, InetAddress.getByName("127.0.0.1"))
        val validStreamId = UUID.randomUUID()
        val stoppedStreamId = UUID.randomUUID()
        val running = AtomicBoolean(true)

        val responderThread = Thread({
            val buf = ByteArray(1024)
            while (running.get() && !responderSocket.isClosed) {
                val pkt = DatagramPacket(buf, buf.size)
                try {
                    responderSocket.receive(pkt)
                } catch (_: Exception) {
                    break
                }
                val msg = ProtocolCodec.decodeDiscovery(pkt.data, pkt.length)
                if (msg is DiscoveryMessage.Discover) {
                    // 1. Stale nonce response -> must be ignored
                    val staleAnnounce = ProtocolCodec.encodeDiscovery(
                        DiscoveryMessage.Announce(
                            nonce = "wrong-nonce",
                            streamId = UUID.randomUUID(),
                            publisherName = "Stale PC",
                            platform = "windows",
                            tcpPort = 45800,
                            listeners = 0,
                            maxListeners = 5,
                        ),
                    )
                    responderSocket.send(DatagramPacket(staleAnnounce, staleAnnounce.size, pkt.address, pkt.port))

                    // 2. Active publisher matching nonce
                    val validAnnounce = ProtocolCodec.encodeDiscovery(
                        DiscoveryMessage.Announce(
                            nonce = msg.nonce,
                            streamId = validStreamId,
                            publisherName = "Living Room PC",
                            platform = "windows",
                            tcpPort = 45800,
                            listeners = 2,
                            maxListeners = 5,
                        ),
                    )
                    responderSocket.send(DatagramPacket(validAnnounce, validAnnounce.size, pkt.address, pkt.port))

                    // 3. Second publisher that immediately emits BYE
                    val byeAnnounce = ProtocolCodec.encodeDiscovery(
                        DiscoveryMessage.Announce(
                            nonce = msg.nonce,
                            streamId = stoppedStreamId,
                            publisherName = "Stopping Phone",
                            platform = "android",
                            tcpPort = 45800,
                            listeners = 1,
                            maxListeners = 5,
                        ),
                    )
                    responderSocket.send(DatagramPacket(byeAnnounce, byeAnnounce.size, pkt.address, pkt.port))

                    val byeMsg = ProtocolCodec.encodeDiscovery(DiscoveryMessage.Bye(streamId = stoppedStreamId))
                    responderSocket.send(DatagramPacket(byeMsg, byeMsg.size, pkt.address, pkt.port))
                }
            }
        }, "mock-discovery-responder").apply {
            isDaemon = true
            start()
        }

        try {
            val found = LanDiscoveryClient.discover(
                broadcastAddress = "127.0.0.1",
                discoveryPort = responderSocket.localPort,
                timeoutMs = 200L,
            )
            assertEquals(1, found.size)
            assertEquals(validStreamId, found[0].streamId)
            assertEquals("Living Room PC", found[0].publisherName)
            assertEquals("windows", found[0].platform)
            assertEquals("127.0.0.1", found[0].host)
            assertEquals(45800, found[0].tcpPort)
            assertEquals(2, found[0].listeners)
            assertEquals(5, found[0].maxListeners)
        } finally {
            running.set(false)
            responderSocket.close()
            responderThread.join(500L)
        }
    }

    @Test
    fun lanDiscoveryQueriesAdditionalBroadcastTargetsAndDeduplicatesStreamId() {
        val responderSocket = DatagramSocket(0, InetAddress.getByName("127.0.0.1"))
        val streamId = UUID.randomUUID()
        val running = AtomicBoolean(true)
        val receivedProbes = CopyOnWriteArrayList<String>()

        val responderThread = Thread({
            val buf = ByteArray(1024)
            while (running.get() && !responderSocket.isClosed) {
                val pkt = DatagramPacket(buf, buf.size)
                try {
                    responderSocket.receive(pkt)
                } catch (_: Exception) {
                    break
                }
                val msg = ProtocolCodec.decodeDiscovery(pkt.data, pkt.length)
                if (msg is DiscoveryMessage.Discover) {
                    receivedProbes.add(msg.nonce)
                    val announce = ProtocolCodec.encodeDiscovery(
                        DiscoveryMessage.Announce(
                            nonce = msg.nonce,
                            streamId = streamId,
                            publisherName = "Studio PC",
                            platform = "windows",
                            tcpPort = 45800,
                            listeners = 0,
                            maxListeners = 5,
                        ),
                    )
                    responderSocket.send(DatagramPacket(announce, announce.size, pkt.address, pkt.port))
                }
            }
        }, "mock-multi-target-discovery").apply {
            isDaemon = true
            start()
        }

        try {
            val found = LanDiscoveryClient.discover(
                broadcastAddress = "127.0.0.1",
                additionalBroadcastAddresses = listOf("127.0.0.1"),
                discoveryPort = responderSocket.localPort,
                timeoutMs = 200L,
                retries = 1,
                bindHost = "127.0.0.1",
            )
            assertEquals(2, receivedProbes.size)
            assertEquals(1, found.size)
            assertEquals(streamId, found.single().streamId)
        } finally {
            running.set(false)
            responderSocket.close()
            responderThread.join(500L)
        }
    }

    @Test
    fun handshakeMediaReceptionFilteringAndGracefulLeave() {
        val server = MockPublisherServer(publisherName = "Pixel 8", platform = "android")
        server.start()

        val jb = JitterBuffer(targetFrames = 2, maxFrames = 10)
        val states = CopyOnWriteArrayList<ListenerState>()
        val client = ListenerClient(
            jitterBuffer = jb,
            deviceName = "TEST-ANDROID",
            heartbeatIntervalMs = 60L,
            connectionTimeoutMs = 1_500L,
            onStateChanged = { status -> states.add(status.state) },
        )

        try {
            client.connect("127.0.0.1", server.tcpPort, autoReconnect = false)
            assertTrue(server.handshakeLatch.await(2, TimeUnit.SECONDS))

            // Wait briefly for state transition to CONNECTED
            waitForCondition(1_000L) { client.status().state == ListenerState.CONNECTED }
            val connectedStatus = client.status()
            assertEquals("Pixel 8", connectedStatus.publisherName)
            assertEquals(server.streamId.toString(), connectedStatus.streamId)
            assertTrue(connectedStatus.localUdpPort > 0)

            // Malformed and foreign streamId packets must be ignored silently
            server.sendRawUdp("invalid-packet".toByteArray())
            server.sendMediaFrame(sequence = 0L, overrideStreamId = UUID.randomUUID())
            Thread.sleep(50L)
            assertEquals(ListenerState.CONNECTED, client.status().state)
            assertEquals(0, jb.bufferedFrames)

            // Valid media frames transition CONNECTED -> PLAYING and fill JitterBuffer
            server.sendMediaFrame(sequence = 0L)
            server.sendMediaFrame(sequence = 1L)
            waitForCondition(1_000L) { client.status().state == ListenerState.PLAYING }
            server.sendMediaFrame(sequence = 2L)
            server.sendMediaFrame(sequence = 3L)
            waitForCondition(1_000L) { client.status().packetsReceived == 4L }
            assertEquals(4L * ProtocolConstants.PAYLOAD_BYTES.toLong(), client.status().bytesReceived)
            assertTrue(jb.ready)
            assertEquals(4, jb.bufferedFrames)

            // Verify periodic HEARTBEAT sent by Listener
            waitForCondition(1_000L) {
                server.receivedMessages.any { it is ControlMessage.Heartbeat }
            }

            // Graceful disconnect sends LEAVE and resets JitterBuffer
            client.disconnect()
            assertTrue(server.leaveLatch.await(2, TimeUnit.SECONDS))
            assertEquals(ListenerState.DISCONNECTED, client.status().state)
            assertEquals(0, jb.bufferedFrames)
            assertTrue(states.contains(ListenerState.CONNECTING))
            assertTrue(states.contains(ListenerState.CONNECTED))
            assertTrue(states.contains(ListenerState.PLAYING))
        } finally {
            client.disconnect()
            server.stop()
        }
    }

    @Test
    fun joinRejectTransitionsToErrorWithoutReconnectLoop() {
        val server = MockPublisherServer(rejectCode = "listener_limit", rejectMessage = "Maximum 5 listeners reached")
        server.start()

        val jb = JitterBuffer(targetFrames = 2, maxFrames = 10)
        val client = ListenerClient(jitterBuffer = jb)

        try {
            client.connect("127.0.0.1", server.tcpPort, autoReconnect = true)
            assertTrue(server.handshakeLatch.await(2, TimeUnit.SECONDS))
            waitForCondition(1_000L) { client.status().state == ListenerState.ERROR }

            val status = client.status()
            assertTrue(status.lastError.contains("Maximum 5 listeners reached"))
            assertTrue(status.terminalFailure)
            // Must not hammer rejected server with reconnect attempts
            Thread.sleep(150L)
            assertEquals(1, server.connectionCount.size)
        } finally {
            client.disconnect()
            server.stop()
        }
    }

    @Test
    fun streamStopAndAutoReconnectRecoverAfterUnexpectedDrop() {
        val server = MockPublisherServer(publisherName = "Workstation")
        server.start()

        val jb = JitterBuffer(targetFrames = 2, maxFrames = 10)
        val client = ListenerClient(
            jitterBuffer = jb,
            heartbeatIntervalMs = 500L,
            connectionTimeoutMs = 2_000L,
            initialReconnectDelayMs = 60L,
            maxReconnectDelayMs = 200L,
        )

        try {
            client.connect("127.0.0.1", server.tcpPort, autoReconnect = true)
            assertTrue(server.handshakeLatch.await(2, TimeUnit.SECONDS))
            waitForCondition(1_000L) { client.status().state == ListenerState.CONNECTED }

            // Drop TCP socket unexpectedly -> autoReconnect must re-establish connection
            server.closeCurrentClientSocket()
            waitForCondition(2_000L) {
                server.connectionCount.size >= 2 && client.status().state == ListenerState.CONNECTED
            }

            // Explicit STREAM_STOP with autoReconnect=false moves cleanly to DISCONNECTED
            client.setAutoReconnect(false)
            server.sendStreamStop("publisher_stopped")
            waitForCondition(1_000L) { client.status().state == ListenerState.DISCONNECTED }
            assertFalse(client.status().autoReconnect)
        } finally {
            client.disconnect()
            server.stop()
        }
    }

    @Test
    fun streamStopWithPublisherKickedReasonDisablesAutoReconnect() {
        val server = MockPublisherServer(publisherName = "Workstation")
        server.start()

        val jb = JitterBuffer(targetFrames = 2, maxFrames = 10)
        val client = ListenerClient(
            jitterBuffer = jb,
            heartbeatIntervalMs = 500L,
            connectionTimeoutMs = 2_000L,
            initialReconnectDelayMs = 60L,
            maxReconnectDelayMs = 200L,
        )

        try {
            client.connect("127.0.0.1", server.tcpPort, autoReconnect = true)
            assertTrue(server.handshakeLatch.await(2, TimeUnit.SECONDS))
            waitForCondition(1_000L) { client.status().state == ListenerState.CONNECTED }
            assertTrue(client.status().autoReconnect)

            // Publisher sends STREAM_STOP with reason = "publisher_kicked"
            server.sendStreamStop("publisher_kicked")
            waitForCondition(1_000L) { client.status().state == ListenerState.DISCONNECTED }
            // Auto-reconnect must be disabled so it doesn't reconnect back
            assertFalse(client.status().autoReconnect)
        } finally {
            client.disconnect()
            server.stop()
        }
    }

    @Test
    fun silenceTimeoutDisconnectsStalePublisher() {
        val server = MockPublisherServer()
        server.start()

        val jb = JitterBuffer(targetFrames = 2, maxFrames = 10)
        val client = ListenerClient(
            jitterBuffer = jb,
            heartbeatIntervalMs = 40L,
            connectionTimeoutMs = 180L,
        )

        try {
            client.connect("127.0.0.1", server.tcpPort, autoReconnect = false)
            assertTrue(server.handshakeLatch.await(2, TimeUnit.SECONDS))
            // Server sends no HEARTBEAT or media packets -> client must time out into ERROR
            waitForCondition(1_500L) { client.status().state == ListenerState.ERROR }
            assertNotNull(client.status().lastError)
            assertFalse(client.status().terminalFailure)
        } finally {
            client.disconnect()
            server.stop()
        }
    }

    private fun waitForCondition(timeoutMs: Long, predicate: () -> Boolean) {
        val deadline = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < deadline) {
            if (predicate()) {
                return
            }
            Thread.sleep(15L)
        }
        assertTrue("Condition was not met within ${timeoutMs}ms", predicate())
    }
}