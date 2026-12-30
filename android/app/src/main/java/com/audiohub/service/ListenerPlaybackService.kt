package com.audiohub.service

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import com.audiohub.listener.AudioTrackPlayer
import com.audiohub.listener.BufferProfile
import com.audiohub.listener.JitterBuffer
import com.audiohub.listener.JitterBufferStats
import com.audiohub.listener.ListenerClient
import com.audiohub.listener.ListenerState
import com.audiohub.listener.ListenerStatus
import com.audiohub.logging.AppLog
import com.audiohub.protocol.ProtocolConstants
import java.util.concurrent.CopyOnWriteArraySet
import java.util.concurrent.atomic.AtomicLong

/**
 * Minimal foreground service (`mediaPlayback`) that keeps an active Android Listener session
 * playing while the screen is off.
 *
 * Holds only a partial CPU wake lock and a standard Wi-Fi lock while a session is active, and
 * releases both as soon as listening stops. No multicast lock or low-latency Wi-Fi lock is held.
 */
class ListenerPlaybackService : Service() {

    companion object {
        private const val TAG = "ListenerPlaybackService"

        private const val ACTION_CONNECT = "com.audiohub.action.LISTENER_CONNECT"
        private const val ACTION_DISCONNECT = "com.audiohub.action.LISTENER_DISCONNECT"

        private const val EXTRA_HOST = "extra_host"
        private const val EXTRA_PORT = "extra_port"
        private const val EXTRA_AUTO_RECONNECT = "extra_auto_reconnect"
        private const val EXTRA_PROFILE = "extra_profile"
        private const val EXTRA_VOLUME = "extra_volume"
        private const val EXTRA_REQUEST_ID = "extra_request_id"

        private const val NOTIFICATION_CHANNEL_ID = "audiohub_listener_channel"
        private const val NOTIFICATION_ID = 4581
        private const val WAKE_LOCK_TAG = "AudioHub:ListenerWakeLock"
        private const val WIFI_LOCK_TAG = "AudioHub:ListenerWifiLock"

        private val requestCounter = AtomicLong(0L)

        @Volatile
        private var activeInstance: ListenerPlaybackService? = null

        @Volatile
        private var configuredProfile: BufferProfile = BufferProfile.STABLE_WIFI

        @Volatile
        private var configuredAutoReconnect: Boolean = true

        @Volatile
        private var configuredVolume: Float = 1.0f

        @Volatile
        private var currentStatus: ListenerStatus = disconnectedStatus()

        private val statusListeners = CopyOnWriteArraySet<(ListenerStatus) -> Unit>()

        /** Returns the latest thread-safe Listener status snapshot. */
        fun getStatus(): ListenerStatus =
            ListenerPlaybackPolicy.resolveStatus(
                cachedStatus = currentStatus,
                liveStatus = activeInstance?.clientStatus(),
            )

        /** Returns the latest jitter-buffer diagnostics snapshot. */
        fun getBufferStats(): JitterBufferStats =
            activeInstance?.let { it.bufferStats() }
                ?: JitterBuffer(profile = configuredProfile).stats()

        /** Registers a listener notified immediately with the current status and on every update. */
        fun addStatusListener(listener: (ListenerStatus) -> Unit) {
            statusListeners.add(listener)
            listener(currentStatus)
        }

        /** Unregisters a previously added status listener. */
        fun removeStatusListener(listener: (ListenerStatus) -> Unit) {
            statusListeners.remove(listener)
        }

        private fun disconnectedStatus(): ListenerStatus = ListenerStatus(
            state = ListenerState.DISCONNECTED,
            host = "",
            tcpPort = ProtocolConstants.DEFAULT_CONTROL_PORT,
            localUdpPort = 0,
            streamId = null,
            publisherName = "",
            packetsReceived = 0L,
            bytesReceived = 0L,
            autoReconnect = false,
            lastError = "",
        )

        private fun publishStatus(status: ListenerStatus) {
            currentStatus = status
            for (listener in statusListeners) {
                runCatching { listener(status) }
            }
        }

        /** Stores the selected buffer profile and applies it live if a service is running. */
        fun setBufferProfile(profile: BufferProfile) {
            val previous = configuredProfile
            configuredProfile = profile
            if (previous != profile) {
                activeInstance?.changeProfile(profile)
            }
        }

        /** Stores the auto-reconnect preference and applies it live if a service is running. */
        fun setAutoReconnect(enabled: Boolean) {
            configuredAutoReconnect = enabled
            activeInstance?.changeAutoReconnect(enabled)
        }

        /** Stores the playback volume and applies it live if a service is running. */
        fun setVolume(volume: Float) {
            val clamped = volume.coerceIn(0.0f, 2.0f)
            configuredVolume = clamped
            activeInstance?.changeVolume(clamped)
        }

        /** Starts a new Listener session in the foreground service. */
        fun connect(
            context: Context,
            host: String,
            tcpPort: Int,
            autoReconnect: Boolean,
        ) {
            val cleanHost = host.trim()
            val requestId = requestCounter.incrementAndGet()
            publishStatus(
                disconnectedStatus().copy(
                    state = ListenerState.CONNECTING,
                    host = cleanHost,
                    tcpPort = tcpPort,
                    autoReconnect = autoReconnect,
                ),
            )

            val intent = Intent(context, ListenerPlaybackService::class.java).apply {
                action = ACTION_CONNECT
                putExtra(EXTRA_HOST, cleanHost)
                putExtra(EXTRA_PORT, tcpPort)
                putExtra(EXTRA_AUTO_RECONNECT, autoReconnect)
                putExtra(EXTRA_PROFILE, configuredProfile.name)
                putExtra(EXTRA_VOLUME, configuredVolume)
                putExtra(EXTRA_REQUEST_ID, requestId)
            }
            context.startForegroundService(intent)
        }

        /** Stops the active Listener session and releases service resources immediately. */
        fun disconnect() {
            requestCounter.incrementAndGet()
            val instance = activeInstance
            if (instance != null) {
                instance.stopListeningAndSelf()
            } else {
                val status = currentStatus
                if (status.state != ListenerState.DISCONNECTED) {
                    publishStatus(
                        status.copy(
                            state = ListenerState.DISCONNECTED,
                            streamId = null,
                            localUdpPort = 0,
                            publisherName = "",
                            lastError = "",
                        ),
                    )
                }
            }
        }
    }

    private val runtimeLock = Any()
    private val generationCounter = AtomicLong(0L)

    @Volatile
    private var activeGeneration: Long = 0L

    @Volatile
    private var suppressDisconnectedGeneration: Long = -1L

    @Volatile
    private var jitterBuffer: JitterBuffer? = null

    @Volatile
    private var client: ListenerClient? = null

    @Volatile
    private var player: AudioTrackPlayer? = null

    @Volatile
    private var stopping: Boolean = false

    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        activeInstance = this
        ensureNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_CONNECT -> {
                val requestId = intent.getLongExtra(EXTRA_REQUEST_ID, -1L)
                if (requestId != -1L && requestId != requestCounter.get()) {
                    stopSelf(startId)
                    return START_NOT_STICKY
                }

                val host = intent.getStringExtra(EXTRA_HOST)?.trim().orEmpty()
                val port = intent.getIntExtra(EXTRA_PORT, ProtocolConstants.DEFAULT_CONTROL_PORT)
                val autoReconnect = intent.getBooleanExtra(
                    EXTRA_AUTO_RECONNECT,
                    configuredAutoReconnect,
                )
                val profileName = intent.getStringExtra(EXTRA_PROFILE)
                val profile = profileName
                    ?.let { name -> runCatching { BufferProfile.valueOf(name) }.getOrNull() }
                    ?: configuredProfile
                val volume = intent.getFloatExtra(EXTRA_VOLUME, configuredVolume)
                    .coerceIn(0.0f, 2.0f)

                configuredProfile = profile
                configuredAutoReconnect = autoReconnect
                configuredVolume = volume
                stopping = false

                startForegroundWithNotification("Connecting to $host:$port")
                acquireSystemLocks()

                if (host.isBlank() || port !in 1..65535) {
                    val errorStatus = disconnectedStatus().copy(
                        state = ListenerState.ERROR,
                        host = host,
                        tcpPort = port,
                        autoReconnect = autoReconnect,
                        lastError = "Invalid Publisher address",
                    )
                    publishStatus(errorStatus)
                    stopListeningAndSelf(errorStatus)
                } else {
                    startListening(host, port, autoReconnect, profile, volume)
                }
                return START_NOT_STICKY
            }
            ACTION_DISCONNECT, null -> {
                stopListeningAndSelf()
                return START_NOT_STICKY
            }
            else -> {
                stopListeningAndSelf()
                return START_NOT_STICKY
            }
        }
    }

    override fun onDestroy() {
        if (!stopping) {
            stopping = true
            stopRuntime()
            releaseSystemLocks()
            val status = currentStatus
            if (status.state != ListenerState.DISCONNECTED) {
                publishStatus(
                    status.copy(
                        state = ListenerState.DISCONNECTED,
                        streamId = null,
                        localUdpPort = 0,
                        publisherName = "",
                        lastError = "",
                    ),
                )
            }
        }
        if (activeInstance === this) {
            activeInstance = null
        }
        super.onDestroy()
    }

    private fun startListening(
        host: String,
        port: Int,
        autoReconnect: Boolean,
        profile: BufferProfile,
        volume: Float,
    ) {
        try {
            val generation = replaceRuntime(profile, autoReconnect, volume)
            val activePlayer = player ?: error("Listener player was not created")
            val activeClient = client ?: error("Listener client was not created")
            activePlayer.start()

            suppressDisconnectedGeneration = generation
            try {
                activeClient.connect(host, port, autoReconnect)
            } finally {
                if (suppressDisconnectedGeneration == generation) {
                    suppressDisconnectedGeneration = -1L
                }
            }
        } catch (t: Throwable) {
            AppLog.e(TAG, "Failed to start Listener playback service", t)
            val errorStatus = currentStatus.copy(
                state = ListenerState.ERROR,
                streamId = null,
                localUdpPort = 0,
                publisherName = "",
                lastError = t.message ?: "Failed to start listener",
            )
            publishStatus(errorStatus)
            stopListeningAndSelf(errorStatus)
        }
    }

    private fun replaceRuntime(
        profile: BufferProfile,
        autoReconnect: Boolean,
        volume: Float,
    ): Long {
        synchronized(runtimeLock) {
            activeGeneration = 0L
            val previousClient = client
            val previousPlayer = player
            client = null
            player = null
            jitterBuffer = null
            runCatching { previousClient?.disconnect() }
            runCatching { previousPlayer?.stop() }

            val nextBuffer = JitterBuffer(profile = profile)
            val generation = generationCounter.incrementAndGet()
            val nextClient = ListenerClient(
                jitterBuffer = nextBuffer,
                onStateChanged = { status -> onClientStateChanged(generation, status) },
            )
            nextClient.setAutoReconnect(autoReconnect)
            val nextPlayer = AudioTrackPlayer(
                jitterBuffer = nextBuffer,
                initialVolume = volume,
            )

            jitterBuffer = nextBuffer
            client = nextClient
            player = nextPlayer
            activeGeneration = generation
            return generation
        }
    }

    private fun changeProfile(profile: BufferProfile) {
        val previousStatus = client?.status() ?: return
        val wasActive = previousStatus.state != ListenerState.DISCONNECTED &&
            previousStatus.state != ListenerState.ERROR
        if (!wasActive || previousStatus.host.isBlank()) {
            return
        }
        startListening(
            host = previousStatus.host,
            port = previousStatus.tcpPort,
            autoReconnect = configuredAutoReconnect,
            profile = profile,
            volume = configuredVolume,
        )
    }

    private fun changeAutoReconnect(enabled: Boolean) {
        client?.setAutoReconnect(enabled)
    }

    private fun changeVolume(volume: Float) {
        player?.volume = volume
    }

    private fun clientStatus(): ListenerStatus? = client?.status()

    private fun bufferStats(): JitterBufferStats =
        synchronized(runtimeLock) {
            jitterBuffer?.stats() ?: JitterBuffer(profile = configuredProfile).stats()
        }

    private fun onClientStateChanged(generation: Long, status: ListenerStatus) {
        if (generation != activeGeneration) {
            return
        }
        if (
            status.state == ListenerState.DISCONNECTED &&
            generation == suppressDisconnectedGeneration
        ) {
            return
        }

        publishStatus(status)
        updateNotification(status)

        if (!ListenerPlaybackPolicy.shouldKeepServiceAlive(status)) {
            stopListeningAndSelf(status)
        }
    }

    private fun stopListeningAndSelf(finalStatusOverride: ListenerStatus? = null) {
        if (stopping) {
            return
        }
        stopping = true
        val previousClient = stopRuntime()
        releaseSystemLocks()

        val finalStatus = finalStatusOverride
            ?: previousClient?.status()?.copy(
                state = ListenerState.DISCONNECTED,
                streamId = null,
                localUdpPort = 0,
                publisherName = "",
                lastError = "",
            )
            ?: currentStatus.copy(
                state = ListenerState.DISCONNECTED,
                streamId = null,
                localUdpPort = 0,
                publisherName = "",
                lastError = "",
            )
        publishStatus(finalStatus)
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun stopRuntime(): ListenerClient? {
        val previousClient: ListenerClient?
        val previousPlayer: AudioTrackPlayer?
        synchronized(runtimeLock) {
            activeGeneration = 0L
            previousClient = client
            previousPlayer = player
            client = null
            player = null
            jitterBuffer = null
        }
        runCatching { previousClient?.disconnect() }
        runCatching { previousPlayer?.stop() }
        return previousClient
    }

    @SuppressLint("WakelockTimeout")
    @Suppress("DEPRECATION")
    private fun acquireSystemLocks() {
        runCatching {
            if (wakeLock == null) {
                val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
                wakeLock = pm.newWakeLock(
                    PowerManager.PARTIAL_WAKE_LOCK,
                    WAKE_LOCK_TAG,
                ).apply {
                    setReferenceCounted(false)
                    acquire()
                }
            }
        }.onFailure {
            AppLog.w(TAG, "Failed to acquire Listener PARTIAL_WAKE_LOCK: ${it.message}")
        }

        val wifiManager = applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
        if (wifiManager != null) {
            runCatching {
                if (wifiLock == null) {
                    wifiLock = wifiManager.createWifiLock(
                        WifiManager.WIFI_MODE_FULL,
                        WIFI_LOCK_TAG,
                    ).apply {
                        setReferenceCounted(false)
                        acquire()
                    }
                }
            }.onFailure {
                AppLog.w(TAG, "Failed to acquire Listener WifiLock: ${it.message}")
            }
        }
    }

    private fun releaseSystemLocks() {
        val currentWifiLock = wifiLock
        wifiLock = null
        if (currentWifiLock != null) {
            runCatching {
                if (currentWifiLock.isHeld) {
                    currentWifiLock.release()
                }
            }
        }

        val currentWakeLock = wakeLock
        wakeLock = null
        if (currentWakeLock != null) {
            runCatching {
                if (currentWakeLock.isHeld) {
                    currentWakeLock.release()
                }
            }
        }
    }

    private fun startForegroundWithNotification(text: String) {
        val notification = buildNotification(text)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK,
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
    }

    private fun updateNotification(status: ListenerStatus) {
        val text = when (status.state) {
            ListenerState.CONNECTING -> "Connecting to ${status.host}:${status.tcpPort}"
            ListenerState.CONNECTED -> "Buffering from ${status.publisherName.ifEmpty { status.host }}"
            ListenerState.PLAYING ->
                "Playing from ${status.publisherName.ifEmpty { status.host }}"
            ListenerState.ERROR ->
                "Reconnecting: ${status.lastError.ifEmpty { "connection error" }}"
            ListenerState.DISCONNECTED -> "Disconnected"
        }
        val manager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        manager.notify(NOTIFICATION_ID, buildNotification(text))
    }

    private fun buildNotification(text: String): Notification =
        Notification.Builder(this, NOTIFICATION_CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle("AudioHub Listening")
            .setContentText(text)
            .setOngoing(true)
            .build()

    private fun ensureNotificationChannel() {
        val manager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val channel = NotificationChannel(
            NOTIFICATION_CHANNEL_ID,
            "AudioHub Listener",
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = "Foreground service notification while listening to a Publisher"
        }
        manager.createNotificationChannel(channel)
    }
}
