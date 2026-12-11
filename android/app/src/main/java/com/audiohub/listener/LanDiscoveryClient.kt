package com.audiohub.listener

import com.audiohub.logging.AppLog
import com.audiohub.protocol.DiscoveryMessage
import com.audiohub.protocol.DiscoveryProtocolException
import com.audiohub.protocol.ProtocolCodec
import com.audiohub.protocol.ProtocolConstants
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.SocketTimeoutException
import java.security.SecureRandom
import java.util.UUID

/** Active Publisher entry discovered on the local area network. */
data class DiscoveredPublisher(
    val streamId: UUID,
    val publisherName: String,
    val platform: String,
    val host: String,
    val tcpPort: Int,
    val listeners: Int,
    val maxListeners: Int,
)

/**
 * Ping-Pong LAN Discovery client (`UDP 45801`).
 *
 * Binds an ephemeral local UDP socket (`0.0.0.0:0`) per scan, broadcasts a `DISCOVER` datagram
 * with a cryptographically random `nonce`, collects matching unicast `ANNOUNCE` replies, and
 * removes any Publisher that broadcasts `BYE` during the scan window.
 */
object LanDiscoveryClient {
    private const val TAG = "LanDiscoveryClient"
    private val secureRandom = SecureRandom()

    fun generateNonce(): String {
        val bytes = ByteArray(8)
        secureRandom.nextBytes(bytes)
        return bytes.joinToString("") { "%02x".format(it) }
    }

    /**
     * Scans the LAN for active AudioHub Publishers within [timeoutMs].
     */
    fun discover(
        broadcastAddress: String = "255.255.255.255",
        discoveryPort: Int = ProtocolConstants.DISCOVERY_PORT,
        timeoutMs: Long = 800L,
        retries: Int = 2,
        bindHost: String = "0.0.0.0",
    ): List<DiscoveredPublisher> {
        require(discoveryPort in 1..65535) { "Invalid discoveryPort: $discoveryPort" }
        require(timeoutMs >= 50L) { "timeoutMs must be >= 50" }

        val nonce = generateNonce()
        val found = LinkedHashMap<UUID, DiscoveredPublisher>()
        val removed = HashSet<UUID>()

        var socket: DatagramSocket? = null
        try {
            socket = DatagramSocket(null).apply {
                reuseAddress = true
                broadcast = true
                bind(InetSocketAddress(InetAddress.getByName(bindHost), 0))
            }

            val discoverBytes = ProtocolCodec.encodeDiscovery(DiscoveryMessage.Discover(nonce = nonce))
            val targetAddr = InetAddress.getByName(broadcastAddress)
            val sendAttempts = retries.coerceAtLeast(1)
            val perSliceMs = (timeoutMs / sendAttempts).coerceAtLeast(40L)

            val recvBuf = ByteArray(ProtocolConstants.MAX_DISCOVERY_DATAGRAM + 64)

            for (attempt in 0 until sendAttempts) {
                socket.send(DatagramPacket(discoverBytes, discoverBytes.size, targetAddr, discoveryPort))
                val sliceDeadline = System.currentTimeMillis() + perSliceMs

                while (true) {
                    val remaining = sliceDeadline - System.currentTimeMillis()
                    if (remaining <= 0L) {
                        break
                    }
                    socket.soTimeout = remaining.toInt().coerceAtLeast(10)
                    val packet = DatagramPacket(recvBuf, recvBuf.size)
                    try {
                        socket.receive(packet)
                    } catch (_: SocketTimeoutException) {
                        break
                    }

                    val msg = try {
                        ProtocolCodec.decodeDiscovery(packet.data, packet.length)
                    } catch (_: DiscoveryProtocolException) {
                        continue
                    }

                    when (msg) {
                        is DiscoveryMessage.Announce -> {
                            if (msg.nonce != nonce || removed.contains(msg.streamId)) {
                                continue
                            }
                            val senderIp = packet.address?.hostAddress ?: continue
                            found[msg.streamId] = DiscoveredPublisher(
                                streamId = msg.streamId,
                                publisherName = msg.publisherName,
                                platform = msg.platform,
                                host = senderIp,
                                tcpPort = msg.tcpPort,
                                listeners = msg.listeners,
                                maxListeners = msg.maxListeners,
                            )
                        }
                        is DiscoveryMessage.Bye -> {
                            removed.add(msg.streamId)
                            found.remove(msg.streamId)
                        }
                        is DiscoveryMessage.Discover -> Unit
                    }
                }
            }
        } catch (t: Throwable) {
            AppLog.w(TAG, "LAN discovery scan failed: ${t.message}")
        } finally {
            runCatching { socket?.close() }
        }

        return found.values.toList()
    }
}