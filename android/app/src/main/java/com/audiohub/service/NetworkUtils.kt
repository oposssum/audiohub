package com.audiohub.service

import java.net.Inet4Address
import java.net.NetworkInterface
import java.util.Collections

/**
 * Network interface inspection helpers for selecting the active local Wi-Fi / LAN IPv4 address
 * and its directed subnet broadcast address.
 */
object NetworkUtils {

    data class LanInterfaceInfo(
        val localIpv4: String,
        val broadcastIpv4: String?,
    )

    data class InterfaceAddressCandidate(
        val interfaceName: String,
        val ipv4: String,
        val isUp: Boolean,
        val isLoopback: Boolean,
        val isPointToPoint: Boolean,
        val isVirtual: Boolean,
        val broadcastIpv4: String? = null,
    )

    /**
     * Resolves the best local LAN IPv4 address on the device (preferring Wi-Fi / hotspot interfaces
     * over cellular or VPN tunnels), or returns `"0.0.0.0"` if none is active.
     */
    fun getLocalWifiIpv4(): String {
        return getPreferredLanInterface()?.localIpv4 ?: "0.0.0.0"
    }

    /**
     * Resolves the preferred active LAN interface IPv4 address together with its directed subnet
     * broadcast address (e.g. `192.168.1.255`), or `null` if no non-loopback IPv4 interface is up.
     */
    fun getPreferredLanInterface(): LanInterfaceInfo? {
        val candidates = enumerateIpv4Candidates()
        return selectPreferredLanInterface(candidates)
    }

    /**
     * Resolves all active non-loopback, non-cellular, non-VPN LAN IPv4 interfaces ordered by
     * discovery priority (`wlan`/`wifi`, then hotspot/Ethernet/USB tethering, then other LANs).
     */
    fun getLanInterfaces(): List<LanInterfaceInfo> {
        return selectLanInterfaces(enumerateIpv4Candidates())
    }

    /**
     * Returns `true` when the device has an active cellular IPv4 interface (`rmnet`/`ccmni`) and
     * no active Wi-Fi/Ethernet/hotspot LAN IPv4 interface.
     */
    fun isCellularOnly(): Boolean {
        return isCellularOnly(enumerateIpv4Candidates())
    }

    /**
     * Resolves the directed IPv4 subnet broadcast address of the preferred active LAN interface,
     * or `null` if unavailable.
     */
    fun getSubnetBroadcastIpv4(): String? {
        return getPreferredLanInterface()?.broadcastIpv4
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
            val ifAddresses = runCatching { nif.interfaceAddresses }.getOrNull().orEmpty()
            for (ifAddr in ifAddresses) {
                val addr = ifAddr.address
                if (addr is Inet4Address && !addr.isLoopbackAddress) {
                    val hostAddress = addr.hostAddress ?: continue
                    val explicitBroadcast = (ifAddr.broadcast as? Inet4Address)
                        ?.hostAddress
                        ?.takeIf { it.isNotBlank() && it != "0.0.0.0" }
                    val resolvedBroadcast = explicitBroadcast
                        ?: computeSubnetBroadcastIpv4(hostAddress, ifAddr.networkPrefixLength.toInt())
                    result.add(
                        InterfaceAddressCandidate(
                            interfaceName = nif.name ?: "",
                            ipv4 = hostAddress,
                            isUp = isUp,
                            isLoopback = isLoopback,
                            isPointToPoint = isP2p,
                            isVirtual = isVirtual,
                            broadcastIpv4 = resolvedBroadcast,
                        ),
                    )
                }
            }
        }
        return result
    }

    internal fun selectPreferredLanInterface(candidates: List<InterfaceAddressCandidate>): LanInterfaceInfo? {
        val active = candidates.filter { it.isUp && !it.isLoopback && it.ipv4 != "127.0.0.1" }
        if (active.isEmpty()) {
            return null
        }
        val best = active.minByOrNull { scoreInterface(it) } ?: return null
        return LanInterfaceInfo(
            localIpv4 = best.ipv4,
            broadcastIpv4 = best.broadcastIpv4,
        )
    }

    internal fun selectLanInterfaces(candidates: List<InterfaceAddressCandidate>): List<LanInterfaceInfo> {
        val activeLan = candidates
            .filter { it.isUp && !it.isLoopback && it.ipv4 != "127.0.0.1" && scoreInterface(it) <= 2 }
            .sortedBy { scoreInterface(it) }
        val seen = LinkedHashSet<Pair<String, String?>>()
        val result = mutableListOf<LanInterfaceInfo>()
        for (candidate in activeLan) {
            val key = candidate.ipv4 to candidate.broadcastIpv4
            if (seen.add(key)) {
                result.add(
                    LanInterfaceInfo(
                        localIpv4 = candidate.ipv4,
                        broadcastIpv4 = candidate.broadcastIpv4,
                    ),
                )
            }
        }
        return result
    }

    internal fun isCellularOnly(candidates: List<InterfaceAddressCandidate>): Boolean {
        val active = candidates.filter { it.isUp && !it.isLoopback && it.ipv4 != "127.0.0.1" }
        if (active.isEmpty()) {
            return false
        }
        val hasLan = active.any { scoreInterface(it) <= 2 }
        val hasCellular = active.any { isCellularInterfaceName(it.interfaceName) }
        return !hasLan && hasCellular
    }

    private fun isCellularInterfaceName(name: String): Boolean {
        val lowered = name.lowercase()
        return lowered.startsWith("rmnet") || lowered.startsWith("ccmni")
    }

    internal fun selectPreferredLanIpv4(candidates: List<InterfaceAddressCandidate>): String? {
        return selectPreferredLanInterface(candidates)?.localIpv4
    }

    internal fun computeSubnetBroadcastIpv4(ipv4: String, prefixLength: Int): String? {
        if (prefixLength !in 1..30) {
            return null
        }
        val parts = ipv4.trim().split('.')
        if (parts.size != 4) {
            return null
        }
        var ipInt = 0
        for (part in parts) {
            if (part.isEmpty() || part.length > 3) {
                return null
            }
            val octet = part.toIntOrNull() ?: return null
            if (octet !in 0..255) {
                return null
            }
            ipInt = (ipInt shl 8) or octet
        }
        val mask = (-1) shl (32 - prefixLength)
        val broadcastInt = ipInt or mask.inv()
        val b0 = (broadcastInt ushr 24) and 0xFF
        val b1 = (broadcastInt ushr 16) and 0xFF
        val b2 = (broadcastInt ushr 8) and 0xFF
        val b3 = broadcastInt and 0xFF
        return "$b0.$b1.$b2.$b3"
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