package com.audiohub.ui

import com.audiohub.listener.BufferProfile
import com.audiohub.listener.DiscoveredPublisher
import com.audiohub.listener.JitterBufferStats
import com.audiohub.listener.ListenerState
import com.audiohub.listener.ListenerStatus
import com.audiohub.service.NetworkUtils
import com.audiohub.service.PublisherState
import com.audiohub.service.PublisherStatus
import java.util.concurrent.CopyOnWriteArraySet
import java.util.concurrent.Executor
import java.util.concurrent.Executors
import kotlin.math.roundToInt

/** Abstraction for LAN discovery scans (`LanDiscoveryClient.discover`). */
fun interface DiscoveryGateway {
    fun discover(): List<DiscoveredPublisher>
}

/** Abstraction for Listener network & audio playback control (`ListenerClient` + `AudioTrackPlayer`). */
interface ListenerGateway {
    fun status(): ListenerStatus
    fun bufferStats(): JitterBufferStats
    fun setBufferProfile(profile: BufferProfile)
    fun setAutoReconnect(enabled: Boolean)
    fun setVolume(volume: Float)
    fun connect(host: String, tcpPort: Int, autoReconnect: Boolean)
    fun disconnect()
}

/** Abstraction for Android `AudioCaptureService` lifecycle control. */
interface BroadcastGateway {
    fun status(): PublisherStatus
    fun requestStartBroadcast(publisherName: String)
    fun requestStopBroadcast()
    fun disconnectListener(clientId: String): Boolean
}

/** Immutable UI snapshot rendered by [MainActivity]. */
data class AudioHubUiState(
    val mode: AppMode,
    val publisherNameInput: String,
    val localWifiIp: String,
    val publisherStatus: PublisherStatus,
    val discoveredPublishers: List<DiscoveredPublisher>,
    val isScanning: Boolean,
    val hostInput: String,
    val portInput: String,
    val bufferProfile: BufferProfile,
    val autoReconnect: Boolean,
    val volumePercent: Int,
    val listenerStatus: ListenerStatus,
    val jitterBufferStats: JitterBufferStats,
    val validationMessage: String,
)

/**
 * Pure-JVM UI state coordinator enforcing mutually exclusive Broadcast/Listen modes,
 * input validation, and user settings persistence.
 */
class AudioHubViewModel(
    private val settingsStore: SettingsStore,
    private val listenerGateway: ListenerGateway,
    private val broadcastGateway: BroadcastGateway,
    private val discoveryGateway: DiscoveryGateway,
    private val localIpProvider: () -> String = { NetworkUtils.getLocalWifiIpv4() },
    private val isCellularOnlyProvider: () -> Boolean = { NetworkUtils.isCellularOnly() },
    private val discoveryExecutor: Executor = Executors.newSingleThreadExecutor { runnable ->
        Thread(runnable, "audiohub-ui-discovery").apply { isDaemon = true }
    },
) {
    companion object {
        const val CELLULAR_ONLY_WARNING =
            "Connected only to cellular data. Connect to Wi-Fi to discover local AudioHub publishers."
    }
    private val lock = Any()
    private val observers = CopyOnWriteArraySet<(AudioHubUiState) -> Unit>()

    @Volatile
    private var settings: UserSettings = settingsStore.load()

    @Volatile
    var state: AudioHubUiState
        private set

    init {
        listenerGateway.setBufferProfile(settings.bufferProfile)
        listenerGateway.setAutoReconnect(settings.autoReconnect)
        listenerGateway.setVolume(settings.volume)

        val initialPubStatus = broadcastGateway.status()
        val initialMode = if (initialPubStatus.state == PublisherState.PUBLISHING ||
            initialPubStatus.state == PublisherState.STARTING
        ) {
            AppMode.BROADCAST
        } else {
            settings.mode
        }

        state = AudioHubUiState(
            mode = initialMode,
            publisherNameInput = settings.publisherName,
            localWifiIp = localIpProvider(),
            publisherStatus = initialPubStatus,
            discoveredPublishers = emptyList(),
            isScanning = false,
            hostInput = settings.lastHost,
            portInput = settings.lastTcpPort.toString(),
            bufferProfile = settings.bufferProfile,
            autoReconnect = settings.autoReconnect,
            volumePercent = (settings.volume * 100f).roundToInt().coerceIn(0, 200),
            listenerStatus = listenerGateway.status(),
            jitterBufferStats = listenerGateway.bufferStats(),
            validationMessage = "",
        )
    }

    fun addObserver(observer: (AudioHubUiState) -> Unit) {
        observers.add(observer)
        observer(state)
    }

    fun removeObserver(observer: (AudioHubUiState) -> Unit) {
        observers.remove(observer)
    }

    /** Switches between [AppMode.LISTEN] and [AppMode.BROADCAST], stopping any active opposite session. */
    fun switchMode(targetMode: AppMode) {
        val shouldRefreshDiscovery: Boolean
        synchronized(lock) {
            if (state.mode == targetMode) {
                return
            }
            if (targetMode == AppMode.BROADCAST) {
                stopListeningInternal()
            } else {
                stopBroadcastingInternal()
            }
            persistSettings(settings.copy(mode = targetMode))
            updateState(
                state.copy(
                    mode = targetMode,
                    localWifiIp = localIpProvider(),
                    publisherStatus = broadcastGateway.status(),
                    listenerStatus = listenerGateway.status(),
                    jitterBufferStats = listenerGateway.bufferStats(),
                    validationMessage = "",
                ),
            )
            shouldRefreshDiscovery = (targetMode == AppMode.LISTEN)
        }
        if (shouldRefreshDiscovery) {
            refreshDiscovery()
        }
    }

    fun updatePublisherNameInput(name: String) {
        synchronized(lock) {
            val clean = name.trim().ifEmpty { settings.publisherName }
            persistSettings(settings.copy(publisherName = clean))
            updateState(state.copy(publisherNameInput = name))
        }
    }

    fun updateHostInput(host: String) {
        synchronized(lock) {
            updateState(state.copy(hostInput = host, validationMessage = ""))
        }
    }

    fun updatePortInput(port: String) {
        synchronized(lock) {
            updateState(state.copy(portInput = port, validationMessage = ""))
        }
    }

    fun selectDiscoveredPublisher(index: Int) {
        synchronized(lock) {
            val chosen = state.discoveredPublishers.getOrNull(index) ?: return
            updateState(
                state.copy(
                    hostInput = chosen.host,
                    portInput = chosen.tcpPort.toString(),
                    validationMessage = "",
                ),
            )
        }
    }

    fun refreshDiscovery() {
        synchronized(lock) {
            if (isCellularOnlyProvider()) {
                updateState(
                    state.copy(
                        discoveredPublishers = emptyList(),
                        isScanning = false,
                        validationMessage = CELLULAR_ONLY_WARNING,
                    ),
                )
                return
            }
            if (state.isScanning) {
                return
            }
            updateState(state.copy(isScanning = true, validationMessage = ""))
        }

        discoveryExecutor.execute {
            val result = runCatching { discoveryGateway.discover() }
            synchronized(lock) {
                result.fold(
                    onSuccess = { publishers ->
                        updateState(
                            state.copy(
                                discoveredPublishers = publishers,
                                isScanning = false,
                            ),
                        )
                    },
                    onFailure = { error ->
                        updateState(
                            state.copy(
                                isScanning = false,
                                validationMessage = "Discovery failed: ${error.message ?: "unknown error"}",
                            ),
                        )
                    },
                )
            }
        }
    }

    fun setBufferProfile(profile: BufferProfile) {
        synchronized(lock) {
            if (state.bufferProfile == profile) {
                return
            }
            listenerGateway.setBufferProfile(profile)
            persistSettings(settings.copy(bufferProfile = profile))
            updateState(
                state.copy(
                    bufferProfile = profile,
                    jitterBufferStats = listenerGateway.bufferStats(),
                ),
            )
        }
    }

    fun setAutoReconnect(enabled: Boolean) {
        synchronized(lock) {
            listenerGateway.setAutoReconnect(enabled)
            persistSettings(settings.copy(autoReconnect = enabled))
            updateState(
                state.copy(
                    autoReconnect = enabled,
                    listenerStatus = listenerGateway.status(),
                ),
            )
        }
    }

    fun setVolumePercent(percent: Int) {
        synchronized(lock) {
            val clampedPercent = percent.coerceIn(0, 200)
            val gain = (clampedPercent / 100.0f).coerceIn(
                UserSettings.MIN_VOLUME,
                UserSettings.MAX_VOLUME,
            )
            listenerGateway.setVolume(gain)
            persistSettings(settings.copy(volume = gain))
            updateState(
                state.copy(
                    volumePercent = clampedPercent,
                ),
            )
        }
    }

    /** Connects or disconnects the Listener session based on current state. */
    fun toggleListenConnection() {
        synchronized(lock) {
            val currentListenerState = listenerGateway.status().state
            if (currentListenerState != ListenerState.DISCONNECTED &&
                currentListenerState != ListenerState.ERROR
            ) {
                stopListeningInternal()
                updateState(
                    state.copy(
                        listenerStatus = listenerGateway.status(),
                        jitterBufferStats = listenerGateway.bufferStats(),
                        validationMessage = "",
                    ),
                )
                return
            }

            val cleanHost = state.hostInput.trim()
            if (cleanHost.isEmpty()) {
                updateState(state.copy(validationMessage = "Enter a Publisher IP address or select one from LAN"))
                return
            }

            val parsedPort = state.portInput.trim().toIntOrNull()
            if (parsedPort == null || parsedPort !in 1..65535) {
                updateState(state.copy(validationMessage = "Port must be between 1 and 65535"))
                return
            }

            // Enforce mutually exclusive mode invariant
            stopBroadcastingInternal()

            persistSettings(
                settings.copy(
                    mode = AppMode.LISTEN,
                    lastHost = cleanHost,
                    lastTcpPort = parsedPort,
                ),
            )

            listenerGateway.setBufferProfile(state.bufferProfile)
            listenerGateway.setVolume(state.volumePercent / 100.0f)
            listenerGateway.connect(cleanHost, parsedPort, state.autoReconnect)

            updateState(
                state.copy(
                    mode = AppMode.LISTEN,
                    hostInput = cleanHost,
                    portInput = parsedPort.toString(),
                    publisherStatus = broadcastGateway.status(),
                    listenerStatus = listenerGateway.status(),
                    jitterBufferStats = listenerGateway.bufferStats(),
                    validationMessage = "",
                ),
            )
        }
    }

    /** Starts or stops Android system audio broadcast based on current Publisher state. */
    fun toggleBroadcast() {
        synchronized(lock) {
            val pubState = broadcastGateway.status().state
            if (pubState == PublisherState.PUBLISHING || pubState == PublisherState.STARTING) {
                stopBroadcastingInternal()
                updateState(
                    state.copy(
                        publisherStatus = broadcastGateway.status(),
                        validationMessage = "",
                    ),
                )
                return
            }

            // Enforce mutually exclusive mode invariant
            stopListeningInternal()

            val resolvedName = state.publisherNameInput.trim().ifEmpty { settings.publisherName }
            persistSettings(
                settings.copy(
                    mode = AppMode.BROADCAST,
                    publisherName = resolvedName,
                ),
            )

            broadcastGateway.requestStartBroadcast(resolvedName)
            updateState(
                state.copy(
                    mode = AppMode.BROADCAST,
                    publisherNameInput = resolvedName,
                    localWifiIp = localIpProvider(),
                    publisherStatus = broadcastGateway.status(),
                    listenerStatus = listenerGateway.status(),
                    jitterBufferStats = listenerGateway.bufferStats(),
                    validationMessage = "",
                ),
            )
        }
    }

    fun disconnectListener(clientId: String): Boolean {
        synchronized(lock) {
            val result = broadcastGateway.disconnectListener(clientId)
            updateState(
                state.copy(
                    publisherStatus = broadcastGateway.status(),
                ),
            )
            return result
        }
    }

    fun onPublisherStatusUpdated(status: PublisherStatus) {
        synchronized(lock) {
            val refreshedIp = if (status.localIp.isNotBlank() && status.localIp != "127.0.0.1") {
                status.localIp
            } else {
                localIpProvider()
            }
            updateState(
                state.copy(
                    localWifiIp = refreshedIp,
                    publisherStatus = status,
                ),
            )
        }
    }

    fun onListenerStatusUpdated(status: ListenerStatus) {
        synchronized(lock) {
            updateState(
                state.copy(
                    listenerStatus = status,
                    jitterBufferStats = listenerGateway.bufferStats(),
                ),
            )
        }
    }

    fun refreshDiagnostics() {
        synchronized(lock) {
            updateState(
                state.copy(
                    localWifiIp = localIpProvider(),
                    publisherStatus = broadcastGateway.status(),
                    listenerStatus = listenerGateway.status(),
                    jitterBufferStats = listenerGateway.bufferStats(),
                ),
            )
        }
    }

    private fun stopListeningInternal() {
        val st = listenerGateway.status().state
        if (st != ListenerState.DISCONNECTED) {
            listenerGateway.disconnect()
        }
    }

    private fun stopBroadcastingInternal() {
        val st = broadcastGateway.status().state
        if (st == PublisherState.PUBLISHING || st == PublisherState.STARTING) {
            broadcastGateway.requestStopBroadcast()
        }
    }

    private fun persistSettings(updated: UserSettings) {
        settings = updated
        settingsStore.save(updated)
    }

    private fun updateState(newState: AudioHubUiState) {
        state = newState
        for (observer in observers) {
            runCatching { observer(newState) }
        }
    }
}