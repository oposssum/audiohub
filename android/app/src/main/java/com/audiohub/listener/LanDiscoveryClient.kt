package com.audiohub.listener

import com.audiohub.logging.AppLog
import com.audiohub.protocol.DiscoveryMessage
import com.audiohub.protocol.DiscoveryProtocolException
import com.audiohub.protocol.ProtocolCodec
import com.audiohub.protocol.ProtocolConstants
import com.audiohub.service.NetworkUtils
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
 * Binds an ephemeral local UDP socket to the active Wi-Fi/LAN IPv4 interface when available
 * (avoiding cellular/VPN routing ambiguity on multi-homed devices), sends `DISCOVER` probes to
 * both limited broadcast (`255.255.255.255`) and the directed subnet broadcast (e.g.
 * `192.168.1.255`), collects matching unicast `ANNOUNCE` replies, and removes any Publisher that
 * emits `BYE` during the scan window.
 */
object LanDiscoveryClient {
    private const val TAG = "LanDiscoveryClient"
    const val DEFAULT_DISCOVERY_TIMEOUT_MS = 1_500L
    const val DEFAULT_DISCOVERY_RETRIES = 3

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
        timeoutMs: Long = DEFAULT_DISCOVERY_TIMEOUT_MS,
        retries: Int = DEFAULT_DISCOVERY_RETRIES,
        bindHost: String = "0.0.0.0",
        additionalBroadcastAddresses: List<String> = emptyList(),
    ): List<DiscoveredPublisher> {
        require(discoveryPort in 1..65535) { "Invalid discoveryPort: $discoveryPort" }
        require(timeoutMs >= 50L) { "timeoutMs must be >= 50" }

        val nonce = generateNonce()
        val found = LinkedHashMap<UUID, DiscoveredPublisher>()
        val removed = HashSet<UUID>()

        val preferredLan = if (bindHost == "0.0.0.0" && broadcastAddress == "255.255.255.255") {
            NetworkUtils.getPreferredLanInterface()
        } else {
            null
        }

        var socket: DatagramSocket? = null
        try {
            socket = openBoundSocket(preferredLan?.localIpv4 ?: bindHost, bindHost)

            val discoverBytes = ProtocolCodec.encodeDiscovery(DiscoveryMessage.Discover(nonce = nonce))
            val targetAddrs = buildTargetAddresses(
                primaryBroadcast = broadcastAddress,
                subnetBroadcast = preferredLan?.broadcastIpv4,
                additionalBroadcasts = additionalBroadcastAddresses,
            )
            val sendAttempts = retries.coerceAtLeast(1)
            val perSliceMs = (timeoutMs / sendAttempts).coerceAtLeast(40L)

            val recvBuf = ByteArray(ProtocolConstants.MAX_DISCOVERY_DATAGRAM + 64)

            for (attempt in 0 until sendAttempts) {
                for (targetAddr in targetAddrs) {
                    runCatching {
                        socket.send(DatagramPacket(discoverBytes, discoverBytes.size, targetAddr, discoveryPort))
                    }
                }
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

    private fun openBoundSocket(preferredBindHost: String, fallbackBindHost: String): DatagramSocket {
        if (preferredBindHost != fallbackBindHost) {
            try {
                return DatagramSocket(null).apply {
                    reuseAddress = true
                    broadcast = true
                    bind(InetSocketAddress(InetAddress.getByName(preferredBindHost), 0))
                }
            } catch (_: Throwable) {
                // Fall back to wildcard bindHost if binding to specific LAN IP fails
            }
        }
        return DatagramSocket(null).apply {
            reuseAddress = true
            broadcast = true
            bind(InetSocketAddress(InetAddress.getByName(fallbackBindHost), 0))
        }
    }

    private fun buildTargetAddresses(
        primaryBroadcast: String,
        subnetBroadcast: String?,
        additionalBroadcasts: List<String>,
    ): List<InetAddress> {
        val targets = mutableListOf<InetAddress>()
        runCatching { InetAddress.getByName(primaryBroadcast) }.getOrNull()?.let { targets.add(it) }
        if (!subnetBroadcast.isNullOrBlank() && subnetBroadcast != primaryBroadcast) {
            runCatching { InetAddress.getByName(subnetBroadcast) }.getOrNull()?.let { targets.add(it) }
        }
        for (extra in additionalBroadcasts) {
            val clean = extra.trim()
            if (clean.isNotEmpty()) {
                runCatching { InetAddress.getByName(clean) }.getOrNull()?.let { targets.add(it) }
            }
        }
        return targets
    }
}