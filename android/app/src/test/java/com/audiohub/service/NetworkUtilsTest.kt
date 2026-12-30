package com.audiohub.service

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class NetworkUtilsTest {

    @Test
    fun selectPreferredLanIpv4_prefersWifiOverCellularAndVpnInterfaces() {
        val candidates = listOf(
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "rmnet_data0",
                ipv4 = "10.120.44.12",
                isUp = true,
                isLoopback = false,
                isPointToPoint = false,
                isVirtual = false,
            ),
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "tun0",
                ipv4 = "10.8.0.2",
                isUp = true,
                isLoopback = false,
                isPointToPoint = true,
                isVirtual = false,
            ),
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "wlan0",
                ipv4 = "192.168.1.42",
                isUp = true,
                isLoopback = false,
                isPointToPoint = false,
                isVirtual = false,
            ),
        )

        assertEquals("192.168.1.42", NetworkUtils.selectPreferredLanIpv4(candidates))
    }

    @Test
    fun selectPreferredLanIpv4_fallsBackToHotspotOrEthernetWhenWlanAbsent() {
        val candidates = listOf(
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "lo",
                ipv4 = "127.0.0.1",
                isUp = true,
                isLoopback = true,
                isPointToPoint = false,
                isVirtual = false,
            ),
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "ap0",
                ipv4 = "192.168.43.1",
                isUp = true,
                isLoopback = false,
                isPointToPoint = false,
                isVirtual = false,
            ),
        )

        assertEquals("192.168.43.1", NetworkUtils.selectPreferredLanIpv4(candidates))
    }

    @Test
    fun selectPreferredLanIpv4_returnsNullWhenNoActiveNonLoopbackIpv4Exists() {
        val candidates = listOf(
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "wlan0",
                ipv4 = "192.168.1.10",
                isUp = false,
                isLoopback = false,
                isPointToPoint = false,
                isVirtual = false,
            ),
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "lo",
                ipv4 = "127.0.0.1",
                isUp = true,
                isLoopback = true,
                isPointToPoint = false,
                isVirtual = false,
            ),
        )

        assertNull(NetworkUtils.selectPreferredLanIpv4(candidates))
    }

    @Test
    fun computeSubnetBroadcastIpv4_calculatesDirectedBroadcastFromIpv4AndPrefix() {
        assertEquals("192.168.1.255", NetworkUtils.computeSubnetBroadcastIpv4("192.168.1.42", 24))
        assertEquals("10.0.255.255", NetworkUtils.computeSubnetBroadcastIpv4("10.0.12.5", 16))
        assertEquals("172.16.31.255", NetworkUtils.computeSubnetBroadcastIpv4("172.16.16.9", 20))
        assertNull(NetworkUtils.computeSubnetBroadcastIpv4("192.168.1.42", 32))
        assertNull(NetworkUtils.computeSubnetBroadcastIpv4("invalid-ip", 24))
    }

    @Test
    fun selectPreferredLanInterface_returnsLocalIpv4AndSubnetBroadcast() {
        val candidates = listOf(
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "wlan0",
                ipv4 = "192.168.50.101",
                isUp = true,
                isLoopback = false,
                isPointToPoint = false,
                isVirtual = false,
                broadcastIpv4 = "192.168.50.255",
            ),
        )

        val selected = NetworkUtils.selectPreferredLanInterface(candidates)
        assertNotNull(selected)
        assertEquals("192.168.50.101", selected?.localIpv4)
        assertEquals("192.168.50.255", selected?.broadcastIpv4)
    }

    @Test
    fun selectLanInterfaces_returnsAllActiveNonCellularNonVpnInterfacesOrderedByPriority() {
        val candidates = listOf(
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "rmnet_data0",
                ipv4 = "10.120.44.12",
                isUp = true,
                isLoopback = false,
                isPointToPoint = false,
                isVirtual = false,
                broadcastIpv4 = "10.120.44.255",
            ),
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "tun0",
                ipv4 = "10.8.0.2",
                isUp = true,
                isLoopback = false,
                isPointToPoint = true,
                isVirtual = false,
                broadcastIpv4 = null,
            ),
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "eth0",
                ipv4 = "192.168.2.50",
                isUp = true,
                isLoopback = false,
                isPointToPoint = false,
                isVirtual = false,
                broadcastIpv4 = "192.168.2.255",
            ),
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "wlan0",
                ipv4 = "192.168.1.42",
                isUp = true,
                isLoopback = false,
                isPointToPoint = false,
                isVirtual = false,
                broadcastIpv4 = "192.168.1.255",
            ),
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "wlan1",
                ipv4 = "192.168.3.10",
                isUp = false,
                isLoopback = false,
                isPointToPoint = false,
                isVirtual = false,
                broadcastIpv4 = "192.168.3.255",
            ),
        )

        val lans = NetworkUtils.selectLanInterfaces(candidates)
        assertEquals(listOf("192.168.1.42", "192.168.2.50"), lans.map { it.localIpv4 })
        assertEquals(listOf("192.168.1.255", "192.168.2.255"), lans.map { it.broadcastIpv4 })
    }

    @Test
    fun isCellularOnly_detectsWhenOnlyCellularDataIsActive() {
        val cellularOnly = listOf(
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "rmnet_data0",
                ipv4 = "10.120.44.12",
                isUp = true,
                isLoopback = false,
                isPointToPoint = false,
                isVirtual = false,
            ),
            NetworkUtils.InterfaceAddressCandidate(
                interfaceName = "wlan0",
                ipv4 = "192.168.1.42",
                isUp = false,
                isLoopback = false,
                isPointToPoint = false,
                isVirtual = false,
            ),
        )
        assertTrue(NetworkUtils.isCellularOnly(cellularOnly))

        val wifiAndCellular = cellularOnly.map {
            if (it.interfaceName == "wlan0") it.copy(isUp = true) else it
        }
        assertFalse(NetworkUtils.isCellularOnly(wifiAndCellular))

        assertFalse(NetworkUtils.isCellularOnly(emptyList()))
    }
}