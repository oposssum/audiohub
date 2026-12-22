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
}
