package com.audiohub.service

import java.net.Inet4Address
import java.net.NetworkInterface
import java.util.Collections

/**
 * Network interface inspection helpers for selecting the active local Wi-Fi / LAN IPv4 address.
 */
object NetworkUtils {

    data class InterfaceAddressCandidate(
        val interfaceName: String,
        val ipv4: String,
        val isUp: Boolean,
        val isLoopback: Boolean,
        val isPointToPoint: Boolean,
        val isVirtual: Boolean,
    )

    /**
     * Resolves the best local LAN IPv4 address on the device (preferring Wi-Fi / hotspot interfaces
     * over cellular or VPN tunnels), or returns `"0.0.0.0"` if none is active.
     */
    fun getLocalWifiIpv4(): String {
        val candidates = enumerateIpv4Candidates()
        return selectPreferredLanIpv4(candidates) ?: "0.0.0.0"
    }

    internal fun enumerateIpv4Candidates(): List<InterfaceAddressCandidate> {
        val interfaces = runCatching { NetworkInterface.getNetworkInterfaces() }.getOrNull()
            ?: return emptyList()
        val result = mutableListOf<InterfaceAddressCandidate>()
        for (nif in Collections.list(interfaces)) {
            val isUp = runCatching { nif.isUp }.getOrDefault(false)
            val isLoopback = runCatching { nif.isLoopback }.getOrDefault(false)
            val isP2p = runCatching { nif.isPointToPoint }.getOrDefault(false)
            val isVirtual = runCatching { nif.isVirtual }.getOrDefault(false)
            for (addr in Collections.list(nif.inetAddresses)) {
                if (addr is Inet4Address && !addr.isLoopbackAddress) {
                    val hostAddress = addr.hostAddress ?: continue
                    result.add(
                        InterfaceAddressCandidate(
                            interfaceName = nif.name ?: "",
                            ipv4 = hostAddress,
                            isUp = isUp,
                            isLoopback = isLoopback,
                            isPointToPoint = isP2p,
                            isVirtual = isVirtual,
                        ),
                    )
                }
            }
        }
        return result
    }

    internal fun selectPreferredLanIpv4(candidates: List<InterfaceAddressCandidate>): String? {
        val active = candidates.filter { it.isUp && !it.isLoopback && it.ipv4 != "127.0.0.1" }
        if (active.isEmpty()) {
            return null
        }
        return active.minByOrNull { scoreInterface(it) }?.ipv4
    }

    private fun scoreInterface(candidate: InterfaceAddressCandidate): Int {
        val name = candidate.interfaceName.lowercase()
        return when {
            name.startsWith("wlan") || name.startsWith("wifi") -> 0
            name.startsWith("ap") || name.startsWith("swlan") || name.startsWith("eth") || name.startsWith("rndis") -> 1
            !candidate.isPointToPoint && !candidate.isVirtual &&
                !name.startsWith("rmnet") && !name.startsWith("ccmni") &&
                !name.startsWith("tun") && !name.startsWith("ppp") -> 2
            name.startsWith("rmnet") || name.startsWith("ccmni") -> 3
            else -> 4
        }
    }
}