package com.audiohub.service

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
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
}