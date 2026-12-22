package com.audiohub.service

import com.audiohub.listener.ListenerState
import com.audiohub.listener.ListenerStatus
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

    private fun status(
        state: ListenerState,
        autoReconnect: Boolean = false,
        terminalFailure: Boolean = false,
    ): ListenerStatus = ListenerStatus(
        state = state,
        host = "192.168.1.10",
        tcpPort = 8765,
        localUdpPort = 0,
        streamId = null,
        publisherName = "",
        packetsReceived = 0L,
        bytesReceived = 0L,
        autoReconnect = autoReconnect,
        lastError = "",
        terminalFailure = terminalFailure,
    )
}
