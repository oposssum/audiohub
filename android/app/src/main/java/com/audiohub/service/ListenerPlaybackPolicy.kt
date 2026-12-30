package com.audiohub.service

import com.audiohub.listener.ListenerState
import com.audiohub.listener.ListenerStatus

/** Decides whether the Android Listener foreground service must stay alive for a listener status. */
internal object ListenerPlaybackPolicy {

    fun shouldKeepServiceAlive(status: ListenerStatus): Boolean = when (status.state) {
        ListenerState.DISCONNECTED -> false
        ListenerState.ERROR -> status.autoReconnect && !status.terminalFailure
        ListenerState.CONNECTING,
        ListenerState.CONNECTED,
        ListenerState.PLAYING -> true
    }

    /**
     * Prefers the live [ListenerClient] status snapshot so polled counters (such as
     * `packetsReceived` and `bytesReceived`) stay current without emitting callbacks per packet.
     * Falls back to [cachedStatus] while starting or stopping to avoid transient UI flicker.
     */
    fun resolveStatus(cachedStatus: ListenerStatus, liveStatus: ListenerStatus?): ListenerStatus =
        if (liveStatus != null &&
            (liveStatus.state != ListenerState.DISCONNECTED || cachedStatus.state == ListenerState.DISCONNECTED)
        ) {
            liveStatus
        } else {
            cachedStatus
        }
}
