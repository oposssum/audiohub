package com.audiohub.service

import com.audiohub.listener.ListenerState
import com.audiohub.listener.ListenerStatus
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ListenerPlaybackPolicyTest {

    @Test
    fun activeStatesKeepListenerServiceAlive() {
        assertTrue(ListenerPlaybackPolicy.shouldKeepServiceAlive(status(ListenerState.CONNECTING)))
        assertTrue(ListenerPlaybackPolicy.shouldKeepServiceAlive(status(ListenerState.CONNECTED)))
        assertTrue(ListenerPlaybackPolicy.shouldKeepServiceAlive(status(ListenerState.PLAYING)))
    }

    @Test
    fun disconnectedStateStopsListenerService() {
        assertFalse(
            ListenerPlaybackPolicy.shouldKeepServiceAlive(
                status(ListenerState.DISCONNECTED, autoReconnect = true),
            ),
        )
    }

    @Test
    fun transientErrorKeepsServiceOnlyWhenAutoReconnectIsEnabled() {
        assertTrue(
            ListenerPlaybackPolicy.shouldKeepServiceAlive(
                status(ListenerState.ERROR, autoReconnect = true),
            ),
        )
        assertFalse(
            ListenerPlaybackPolicy.shouldKeepServiceAlive(
                status(ListenerState.ERROR, autoReconnect = false),
            ),
        )
    }

    @Test
    fun terminalErrorAlwaysStopsListenerService() {
        assertFalse(
            ListenerPlaybackPolicy.shouldKeepServiceAlive(
                status(
                    ListenerState.ERROR,
                    autoReconnect = true,
                    terminalFailure = true,
                ),
            ),
        )
    }

    @Test
    fun resolveStatusPrefersLivePacketCountsOverStaleCachedStatus() {
        val stale = status(ListenerState.PLAYING, packetsReceived = 1L, bytesReceived = 960L)
        val live = status(ListenerState.PLAYING, packetsReceived = 42L, bytesReceived = 40_320L)

        val resolved = ListenerPlaybackPolicy.resolveStatus(cachedStatus = stale, liveStatus = live)

        assertEquals(42L, resolved.packetsReceived)
        assertEquals(40_320L, resolved.bytesReceived)
    }

    @Test
    fun resolveStatusFallsBackToCachedStatusWhenLiveIsNullOrStarting() {
        val connecting = status(ListenerState.CONNECTING)
        val transientDisconnected = status(ListenerState.DISCONNECTED)

        assertEquals(
            connecting,
            ListenerPlaybackPolicy.resolveStatus(cachedStatus = connecting, liveStatus = null),
        )
        assertEquals(
            connecting,
            ListenerPlaybackPolicy.resolveStatus(
                cachedStatus = connecting,
                liveStatus = transientDisconnected,
            ),
        )
    }

    private fun status(
        state: ListenerState,
        autoReconnect: Boolean = false,
        terminalFailure: Boolean = false,
        packetsReceived: Long = 0L,
        bytesReceived: Long = 0L,
    ): ListenerStatus = ListenerStatus(
        state = state,
        host = "192.168.1.10",
        tcpPort = 8765,
        localUdpPort = 0,
        streamId = null,
        publisherName = "",
        packetsReceived = packetsReceived,
        bytesReceived = bytesReceived,
        autoReconnect = autoReconnect,
        lastError = "",
        terminalFailure = terminalFailure,
    )
}
