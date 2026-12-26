package com.audiohub.service

import android.annotation.SuppressLint
import android.app.Activity
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioPlaybackCaptureConfiguration
import android.media.AudioRecord
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import com.audiohub.logging.AppLog
import com.audiohub.protocol.ProtocolConstants
import java.util.concurrent.CopyOnWriteArraySet
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Android Foreground Service (`mediaProjection`) capturing device playback audio non-destructively
 * (`48 kHz`, `stereo`, `16-bit s16le`, `5 ms` = `960` bytes) and broadcasting it via [PublisherEngine].
 *
 * Holds a [WifiManager.MulticastLock] while broadcasting so the Wi-Fi driver delivers incoming
 * UDP broadcast `DISCOVER` probes on port `45801`, as well as a partial CPU wake lock and
 * low-latency Wi-Fi lock so heartbeat/timeout supervision stays responsive with the screen off.
 */
class AudioCaptureService : Service() {

    companion object {
        private const val TAG = "AudioCaptureService"

        const val ACTION_START = "com.audiohub.action.START_CAPTURE"
        const val ACTION_STOP = "com.audiohub.action.STOP_CAPTURE"

        const val EXTRA_RESULT_CODE = "extra_result_code"
        const val EXTRA_RESULT_DATA = "extra_result_data"
        const val EXTRA_PUBLISHER_NAME = "extra_publisher_name"

        private const val NOTIFICATION_CHANNEL_ID = "audiohub_publisher_channel"
        private const val NOTIFICATION_ID = 4580
        private const val WAKE_LOCK_TAG = "AudioHub:PublisherWakeLock"
        private const val WIFI_LOCK_TAG = "AudioHub:PublisherWifiLock"
        private const val MULTICAST_LOCK_TAG = "AudioHub:DiscoveryMulticastLock"

        @Volatile
        private var currentStatus: PublisherStatus = PublisherStatus(
            state = PublisherState.IDLE,
            streamId = null,
            publisherName = PublisherEngine.resolveDefaultDeviceName(),
            localIp = NetworkUtils.getLocalWifiIpv4(),
            tcpPort = ProtocolConstants.DEFAULT_CONTROL_PORT,
            discoveryPort = ProtocolConstants.DISCOVERY_PORT,
            listenersCount = 0,
            maxListeners = ProtocolConstants.MAX_LISTENERS,
            listeners = emptyList(),
            packetsSent = 0L,
            bytesSent = 0L,
            droppedQueueFrames = 0L,
            lastError = "",
        )

        private val statusListeners = CopyOnWriteArraySet<(PublisherStatus) -> Unit>()
        private var activeEngine: PublisherEngine? = null

        /** Returns the latest thread-safe Publisher status snapshot. */
        fun getStatus(): PublisherStatus = currentStatus

        fun disconnectListener(clientId: String): Boolean {
            return activeEngine?.disconnectListener(clientId) ?: false
        }

        /** Registers a listener notified immediately with the current status and on every update. */
        fun addStatusListener(listener: (PublisherStatus) -> Unit) {
            statusListeners.add(listener)
            listener(currentStatus)
        }

        /** Unregisters a previously added status listener. */
        fun removeStatusListener(listener: (PublisherStatus) -> Unit) {
            statusListeners.remove(listener)
        }

        private fun publishStatus(status: PublisherStatus) {
            currentStatus = status
            for (listener in statusListeners) {
                runCatching { listener(status) }
            }
        }

        fun buildStartIntent(
            context: Context,
            resultCode: Int,
            resultData: Intent,
            publisherName: String? = null,
        ): Intent {
            return Intent(context, AudioCaptureService::class.java).apply {
                action = ACTION_START
                putExtra(EXTRA_RESULT_CODE, resultCode)
                putExtra(EXTRA_RESULT_DATA, resultData)
                if (!publisherName.isNullOrBlank()) {
                    putExtra(EXTRA_PUBLISHER_NAME, publisherName.trim())
                }
            }
        }

        fun buildStopIntent(context: Context): Intent {
            return Intent(context, AudioCaptureService::class.java).apply {
                action = ACTION_STOP
            }
        }
    }

    private val capturing = AtomicBoolean(false)
    private var mediaProjection: MediaProjection? = null
    private var audioRecord: AudioRecord? = null
    private var captureThread: Thread? = null
    private var publisherEngine: PublisherEngine? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null
    private var multicastLock: WifiManager.MulticastLock? = null

    private val projectionCallback = object : MediaProjection.Callback() {
        override fun onStop() {
            AppLog.i(TAG, "MediaProjection stopped by system")
            stopBroadcastAndSelf()
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        ensureNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                stopBroadcastAndSelf()
                return START_NOT_STICKY
            }
            ACTION_START -> {
                val resultCode = intent.getIntExtra(EXTRA_RESULT_CODE, Activity.RESULT_CANCELED)
                val resultData = extractResultDataIntent(intent)
                val customName = intent.getStringExtra(EXTRA_PUBLISHER_NAME)

                if (resultCode != Activity.RESULT_OK || resultData == null) {
                    AppLog.e(TAG, "Missing valid MediaProjection consent extras")
                    updateErrorStatus("MediaProjection permission was not granted")
                    stopSelf()
                    return START_NOT_STICKY
                }

                startForegroundWithNotification(listenersCount = 0)
                startBroadcast(resultCode, resultData, customName)
                return START_NOT_STICKY
            }
            else -> {
                stopSelf()
                return START_NOT_STICKY
            }
        }
    }

    override fun onDestroy() {
        cleanupResources()
        super.onDestroy()
    }

    @SuppressLint("MissingPermission")
    private fun startBroadcast(resultCode: Int, resultData: Intent, customName: String?) {
        if (capturing.get()) {
            return
        }

        try {
            acquireSystemLocks()

            val projectionManager = getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
            val projection = projectionManager.getMediaProjection(resultCode, resultData)
                ?: throw IllegalStateException("MediaProjectionManager returned null projection")

            projection.registerCallback(projectionCallback, null)
            mediaProjection = projection

            val captureConfig = AudioPlaybackCaptureConfiguration.Builder(projection)
                .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
                .addMatchingUsage(AudioAttributes.USAGE_GAME)
                .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN)
                .build()

            val audioFormat = AudioFormat.Builder()
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setSampleRate(ProtocolConstants.SAMPLE_RATE)
                .setChannelMask(AudioFormat.CHANNEL_IN_STEREO)
                .build()

            val minHardwareBuffer = AudioRecord.getMinBufferSize(
                ProtocolConstants.SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_STEREO,
                AudioFormat.ENCODING_PCM_16BIT,
            ).coerceAtLeast(ProtocolConstants.PAYLOAD_BYTES * 4)

            val record = AudioRecord.Builder()
                .setAudioFormat(audioFormat)
                .setBufferSizeInBytes(minHardwareBuffer * 2)
                .setAudioPlaybackCaptureConfig(captureConfig)
                .build()

            if (record.state != AudioRecord.STATE_INITIALIZED) {
                record.release()
                throw IllegalStateException("AudioRecord failed to initialize for playback capture")
            }

            val resolvedName = customName?.takeIf { it.isNotBlank() }
                ?: PublisherEngine.resolveDefaultDeviceName()

            val engine = PublisherEngine(
                publisherName = resolvedName,
                onStatusChanged = { latest ->
                    publishStatus(latest)
                    if (latest.state == PublisherState.PUBLISHING) {
                        updateNotification(latest.listenersCount, latest.localIp)
                        handlePowerSavingCapture(record, latest.listenersCount)
                    }
                },
            )
            engine.start()
            publisherEngine = engine
            activeEngine = engine

            record.startRecording()
            if (record.recordingState != AudioRecord.RECORDSTATE_RECORDING) {
                record.release()
                throw IllegalStateException("AudioRecord failed to enter RECORDSTATE_RECORDING")
            }

            audioRecord = record
            capturing.set(true)

            captureThread = Thread({ runAudioCaptureLoop(record, engine) }, "audiohub-pcm-capture").apply {
                priority = Thread.MAX_PRIORITY
                isDaemon = true
                start()
            }

            AppLog.i(TAG, "AudioPlaybackCapture started at 48 kHz stereo (5 ms frames)")
        } catch (t: Throwable) {
            AppLog.e(TAG, "Failed to start AudioCaptureService", t)
            val errorMsg = t.message ?: "Failed to start audio capture"
            cleanupResources()
            updateErrorStatus(errorMsg)
            stopSelf()
        }
    }

    private fun handlePowerSavingCapture(record: AudioRecord, listenersCount: Int) {
        runCatching {
            if (listenersCount == 0) {
                if (record.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
                    record.stop()
                    AppLog.i(TAG, "AudioPlaybackCapture paused (0 listeners)")
                }
            } else {
                if (record.recordingState != AudioRecord.RECORDSTATE_RECORDING) {
                    record.startRecording()
                    AppLog.i(TAG, "AudioPlaybackCapture resumed ($listenersCount listeners connected)")
                }
            }
        }
    }

    private fun runAudioCaptureLoop(record: AudioRecord, engine: PublisherEngine) {
        val frameBuffer = ByteArray(ProtocolConstants.PAYLOAD_BYTES)
        while (capturing.get() && !Thread.currentThread().isInterrupted) {
            if (record.recordingState != AudioRecord.RECORDSTATE_RECORDING) {
                try {
                    Thread.sleep(50L)
                } catch (_: InterruptedException) {
                    break
                }
                continue
            }
            var offset = 0
            while (offset < frameBuffer.size && capturing.get() && record.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
                val read = record.read(
                    frameBuffer,
                    offset,
                    frameBuffer.size - offset,
                    AudioRecord.READ_BLOCKING,
                )
                if (read > 0) {
                    offset += read
                } else if (read < 0) {
                    try {
                        Thread.sleep(20L)
                    } catch (_: InterruptedException) {
                        break
                    }
                    break
                }
            }
            if (offset == frameBuffer.size && capturing.get() && record.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
                engine.enqueueFrame(frameBuffer)
            }
        }
    }

    private fun stopBroadcastAndSelf() {
        cleanupResources()
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun cleanupResources() {
        capturing.set(false)
        activeEngine = null

        val record = audioRecord
        audioRecord = null
        if (record != null) {
            runCatching {
                if (record.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
                    record.stop()
                }
            }
            runCatching { record.release() }
        }

        val thread = captureThread
        captureThread = null
        if (thread != null && thread !== Thread.currentThread()) {
            runCatching { thread.join(1_000L) }
        }

        val engine = publisherEngine
        publisherEngine = null
        if (engine != null) {
            runCatching { engine.stop() }
            publishStatus(engine.status())
        } else {
            publishStatus(
                currentStatus.copy(
                    state = PublisherState.IDLE,
                    streamId = null,
                    listenersCount = 0,
                    listeners = emptyList(),
                ),
            )
        }

        val projection = mediaProjection
        mediaProjection = null
        if (projection != null) {
            runCatching { projection.unregisterCallback(projectionCallback) }
            runCatching { projection.stop() }
        }

        releaseSystemLocks()
    }

    @SuppressLint("WakelockTimeout")
    private fun acquireSystemLocks() {
        runCatching {
            if (wakeLock == null) {
                val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
                wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKE_LOCK_TAG).apply {
                    setReferenceCounted(false)
                    acquire()
                }
            }
        }.onFailure {
            AppLog.w(TAG, "Failed to acquire PARTIAL_WAKE_LOCK: ${it.message}")
        }

        val wifiManager = applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
        if (wifiManager != null) {
            runCatching {
                if (wifiLock == null) {
                    val mode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                        WifiManager.WIFI_MODE_FULL_LOW_LATENCY
                    } else {
                        @Suppress("DEPRECATION")
                        WifiManager.WIFI_MODE_FULL_HIGH_PERF
                    }
                    wifiLock = wifiManager.createWifiLock(mode, WIFI_LOCK_TAG).apply {
                        setReferenceCounted(false)
                        acquire()
                    }
                }
            }.onFailure {
                AppLog.w(TAG, "Failed to acquire WifiLock: ${it.message}")
            }

            runCatching {
                if (multicastLock == null) {
                    multicastLock = wifiManager.createMulticastLock(MULTICAST_LOCK_TAG).apply {
                        setReferenceCounted(false)
                        acquire()
                    }
                }
            }.onFailure {
                AppLog.w(TAG, "Failed to acquire MulticastLock: ${it.message}")
            }
        }
    }

    private fun releaseSystemLocks() {
        val mLock = multicastLock
        multicastLock = null
        if (mLock != null) {
            runCatching {
                if (mLock.isHeld) {
                    mLock.release()
                }
            }
        }

        val wLock = wifiLock
        wifiLock = null
        if (wLock != null) {
            runCatching {
                if (wLock.isHeld) {
                    wLock.release()
                }
            }
        }

        val pLock = wakeLock
        wakeLock = null
        if (pLock != null) {
            runCatching {
                if (pLock.isHeld) {
                    pLock.release()
                }
            }
        }
    }

    private fun updateErrorStatus(message: String) {
        publishStatus(
            currentStatus.copy(
                state = PublisherState.ERROR,
                streamId = null,
                listenersCount = 0,
                listeners = emptyList(),
                lastError = message,
            ),
        )
    }

    private fun startForegroundWithNotification(listenersCount: Int) {
        val notification = buildNotification(listenersCount, NetworkUtils.getLocalWifiIpv4())
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION,
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
    }

    private fun updateNotification(listenersCount: Int, localIp: String) {
        val manager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        manager.notify(NOTIFICATION_ID, buildNotification(listenersCount, localIp))
    }

    private fun buildNotification(listenersCount: Int, localIp: String): Notification {
        return Notification.Builder(this, NOTIFICATION_CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle("AudioHub Broadcasting")
            .setContentText("IP $localIp:${ProtocolConstants.DEFAULT_CONTROL_PORT} • Listeners: $listenersCount/${ProtocolConstants.MAX_LISTENERS}")
            .setOngoing(true)
            .build()
    }

    private fun ensureNotificationChannel() {
        val manager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val channel = NotificationChannel(
            NOTIFICATION_CHANNEL_ID,
            "AudioHub Broadcast",
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = "Foreground service notification while streaming device audio"
        }
        manager.createNotificationChannel(channel)
    }

    @Suppress("DEPRECATION")
    private fun extractResultDataIntent(intent: Intent): Intent? {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent.getParcelableExtra(EXTRA_RESULT_DATA, Intent::class.java)
        } else {
            intent.getParcelableExtra(EXTRA_RESULT_DATA)
        }
    }
}