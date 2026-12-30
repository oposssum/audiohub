package com.audiohub.listener

import com.audiohub.protocol.DiscoveryMessage
import com.audiohub.protocol.ProtocolCodec
import com.audiohub.protocol.ProtocolConstants
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetSocketAddress
import java.net.SocketException
import java.util.UUID
import java.util.concurrent.atomic.AtomicBoolean

class LanDiscoveryClientTest {

    private val openSockets = mutableListOf<DatagramSocket>()
    private val workerThreads = mutableListOf<Thread>()
    private val running = AtomicBoolean(true)

    @After
    fun tearDown() {
        running.set(false)
        openSockets.forEach { runCatching { it.close() } }
        openSockets.clear()
        workerThreads.forEach { runCatching { it.join(500L) } }
        workerThreads.clear()
    }

    private fun startMockPublisherResponder(
        streamId: UUID = UUID.randomUUID(),
        publisherName: String = "Windows-PC",
        platform: String = "windows",
        tcpPort: Int = 45800,
        listeners: Int = 1,
        maxListeners: Int = 5,
        replyDelayMs: Long = 0L,
        emitWrongNonceFirst: Boolean = false,
        emitByeAfterAnnounce: Boolean = false,
    ): DatagramSocket {
        val sock = DatagramSocket(InetSocketAddress("127.0.0.1", 0)).apply {
            soTimeout = 2_000
        }
        openSockets.add(sock)

        val thread = Thread({
            val buf = ByteArray(ProtocolConstants.MAX_DISCOVERY_DATAGRAM + 64)
            var replied = false
            while (running.get() && !sock.isClosed && !replied) {
                val pkt = DatagramPacket(buf, buf.size)
                try {
                    sock.receive(pkt)
                } catch (_: SocketException) {
                    break
                } catch (_: Throwable) {
                    continue
                }

                val msg = runCatching {
                    ProtocolCodec.decodeDiscovery(pkt.data, pkt.length)
                }.getOrNull() ?: continue

                if (msg !is DiscoveryMessage.Discover) {
                    continue
                }

                if (replyDelayMs > 0L) {
                    Thread.sleep(replyDelayMs)
                }

                if (emitWrongNonceFirst) {
                    val staleAnnounce = DiscoveryMessage.Announce(
                        nonce = "00000000deadbeef",
                        streamId = UUID.randomUUID(),
                        publisherName = "Stale-Publisher",
                        platform = "windows",
                        tcpPort = 45800,
                        listeners = 0,
                        maxListeners = 5,
                    )
                    val staleWire = ProtocolCodec.encodeDiscovery(staleAnnounce)
                    sock.send(DatagramPacket(staleWire, staleWire.size, pkt.address, pkt.port))
                }

                val announce = DiscoveryMessage.Announce(
                    nonce = msg.nonce,
                    streamId = streamId,
                    publisherName = publisherName,
                    platform = platform,
                    tcpPort = tcpPort,
                    listeners = listeners,
                    maxListeners = maxListeners,
                )
                val wire = ProtocolCodec.encodeDiscovery(announce)
                sock.send(DatagramPacket(wire, wire.size, pkt.address, pkt.port))

                if (emitByeAfterAnnounce) {
                    Thread.sleep(20L)
                    val byeWire = ProtocolCodec.encodeDiscovery(DiscoveryMessage.Bye(streamId = streamId))
                    sock.send(DatagramPacket(byeWire, byeWire.size, pkt.address, pkt.port))
                }
                replied = true
            }
        }, "test-discovery-responder-${sock.localPort}").apply {
            isDaemon = true
            start()
        }
        workerThreads.add(thread)
        return sock
    }

    @Test
    fun discover_matchesNonceAndIgnoresStaleResponses() {
        val expectedId = UUID.randomUUID()
        val responder = startMockPublisherResponder(
            streamId = expectedId,
            publisherName = "Gaming-Rig",
            platform = "windows",
            tcpPort = 45800,
            listeners = 2,
            maxListeners = 5,
            emitWrongNonceFirst = true,
        )

        val discovered = LanDiscoveryClient.discover(
            broadcastAddress = "127.0.0.1",
            discoveryPort = responder.localPort,
            timeoutMs = 300L,
            retries = 2,
            bindHost = "127.0.0.1",
        )

        assertEquals(1, discovered.size)
        val item = discovered.single()
        assertEquals(expectedId, item.streamId)
        assertEquals("Gaming-Rig", item.publisherName)
        assertEquals("windows", item.platform)
        assertEquals("127.0.0.1", item.host)
        assertEquals(45800, item.tcpPort)
        assertEquals(2, item.listeners)
        assertEquals(5, item.maxListeners)
    }

    @Test
    fun discover_removesPublisherWhenByeReceivedDuringScanWindow() {
        val departingId = UUID.randomUUID()
        val responder = startMockPublisherResponder(
            streamId = departingId,
            publisherName = "Departing-Phone",
            platform = "android",
            emitByeAfterAnnounce = true,
        )

        val discovered = LanDiscoveryClient.discover(
            broadcastAddress = "127.0.0.1",
            discoveryPort = responder.localPort,
            timeoutMs = 350L,
            retries = 2,
            bindHost = "127.0.0.1",
        )

        assertTrue("Expected publisher that sent BYE to be excluded", discovered.isEmpty())
    }

    @Test
    fun discover_defaultWindow_findsPublisherWithDelayedWifiDtimReply() {
        val expectedId = UUID.randomUUID()
        val responder = startMockPublisherResponder(
            streamId = expectedId,
            publisherName = "Delayed-WiFi-PC",
            platform = "windows",
            replyDelayMs = 950L,
        )

        val discovered = LanDiscoveryClient.discover(
            broadcastAddress = "127.0.0.1",
            discoveryPort = responder.localPort,
            bindHost = "127.0.0.1",
        )

        assertEquals(1, discovered.size)
        assertEquals(expectedId, discovered.single().streamId)
        assertEquals("Delayed-WiFi-PC", discovered.single().publisherName)
    }

    @Test
    fun discover_probesAllProvidedLanInterfacesAndDeduplicatesResults() {
        val streamA = UUID.randomUUID()
        val streamB = UUID.randomUUID()
        val responderA = startMockPublisherResponder(streamId = streamA, publisherName = "PC-A")
        val responderB = startMockPublisherResponder(streamId = streamB, publisherName = "PC-B")

        val lanInterfaces = listOf(
            com.audiohub.service.NetworkUtils.LanInterfaceInfo(
                localIpv4 = "127.0.0.1",
                broadcastIpv4 = "127.0.0.1",
            ),
            com.audiohub.service.NetworkUtils.LanInterfaceInfo(
                localIpv4 = "127.0.0.1",
                broadcastIpv4 = "127.0.0.1",
            ),
        )

        val discovered = LanDiscoveryClient.discover(
            broadcastAddress = "127.0.0.1",
            discoveryPort = responderA.localPort,
            timeoutMs = 200L,
            retries = 1,
            lanInterfaces = lanInterfaces,
        )

        assertEquals(1, discovered.size)
        assertEquals(streamA, discovered.single().streamId)
        responderB.close()
    }
}