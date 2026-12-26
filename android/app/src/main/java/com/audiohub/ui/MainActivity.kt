package com.audiohub.ui

import android.Manifest
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.media.projection.MediaProjectionManager
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.Editable
import android.text.TextWatcher
import android.view.View
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.RadioButton
import android.widget.RadioGroup
import android.widget.SeekBar
import android.widget.TextView
import com.audiohub.R
import com.audiohub.listener.BufferProfile
import com.audiohub.service.ConnectedListenerInfo
import com.audiohub.listener.DiscoveredPublisher
import com.audiohub.listener.JitterBufferStats
import com.audiohub.listener.LanDiscoveryClient
import com.audiohub.listener.ListenerState
import com.audiohub.listener.ListenerStatus
import com.audiohub.service.AudioCaptureService
import com.audiohub.service.ListenerPlaybackService
import com.audiohub.service.PublisherState
import com.audiohub.service.PublisherStatus

/**
 * Unified Android UI supporting mutually exclusive **Listen (Listener)** and
 * **Broadcast (Publisher)** modes without AndroidX/Material dependencies.
 */
class MainActivity : Activity() {

    companion object {
        private const val REQ_CODE_PERMISSIONS = 4501
        private const val REQ_CODE_MEDIA_PROJECTION = 4502
        private const val REQ_CODE_LISTENER_NOTIFICATIONS = 4503
        private const val POLL_INTERVAL_MS = 300L
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private var viewModel: AudioHubViewModel? = null
    private var listenerStatusListener: ((ListenerStatus) -> Unit)? = null
    private var pendingPublisherName: String? = null
    private var isRendering = false

    // Header
    private lateinit var appVersionText: TextView

    // Mode switch
    private lateinit var modeRadioGroup: RadioGroup
    private lateinit var radioListenMode: RadioButton
    private lateinit var radioBroadcastMode: RadioButton

    // Mode containers
    private lateinit var listenContainer: LinearLayout
    private lateinit var broadcastContainer: LinearLayout

    // Listen mode widgets
    private lateinit var discoveredListView: ListView
    private lateinit var discoveredEmptyText: TextView
    private lateinit var refreshDiscoveryButton: Button
    private lateinit var hostEditText: EditText
    private lateinit var portEditText: EditText
    private lateinit var profileRadioGroup: RadioGroup
    private lateinit var radioStableWifi: RadioButton
    private lateinit var radioLowLatency: RadioButton
    private lateinit var autoReconnectCheckBox: CheckBox
    private lateinit var volumeSeekBar: SeekBar
    private lateinit var volumePercentText: TextView
    private lateinit var connectToggleButton: Button
    private lateinit var listenStatusText: TextView
    private lateinit var listenStatsText: TextView

    // Broadcast mode widgets
    private lateinit var publisherNameEditText: EditText
    private lateinit var broadcastEndpointText: TextView
    private lateinit var broadcastListenersText: TextView
    private lateinit var connectedListenersListView: ListView
    private lateinit var disconnectSelectedListenerButton: Button
    private lateinit var broadcastToggleButton: Button
    private lateinit var broadcastStatusText: TextView

    private lateinit var discoveredAdapter: ArrayAdapter<String>
    private lateinit var connectedListenersAdapter: ArrayAdapter<String>
    private var connectedListenersSnapshot: List<ConnectedListenerInfo> = emptyList()

    private val publisherStatusListener: (PublisherStatus) -> Unit = { status ->
        mainHandler.post { viewModel?.onPublisherStatusUpdated(status) }
    }

    private val uiObserver: (AudioHubUiState) -> Unit = { state ->
        mainHandler.post { renderState(state) }
    }

    private val diagnosticPollTask = object : Runnable {
        override fun run() {
            viewModel?.refreshDiagnostics()
            mainHandler.postDelayed(this, POLL_INTERVAL_MS)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        bindViews()

        val settingsStore = SharedPreferencesSettingsStore(this)
        val statusListener: (ListenerStatus) -> Unit = { latestListenerStatus ->
            mainHandler.post { viewModel?.onListenerStatusUpdated(latestListenerStatus) }
        }
        listenerStatusListener = statusListener

        val listenerGateway = object : ListenerGateway {
            override fun status(): ListenerStatus = ListenerPlaybackService.getStatus()

            override fun bufferStats(): JitterBufferStats = ListenerPlaybackService.getBufferStats()

            override fun setBufferProfile(profile: BufferProfile) {
                ListenerPlaybackService.setBufferProfile(profile)
            }

            override fun setAutoReconnect(enabled: Boolean) {
                ListenerPlaybackService.setAutoReconnect(enabled)
            }

            override fun setVolume(volume: Float) {
                ListenerPlaybackService.setVolume(volume)
            }

            override fun connect(host: String, tcpPort: Int, autoReconnect: Boolean) {
                ensureListenerNotificationPermission()
                ListenerPlaybackService.connect(
                    context = this@MainActivity,
                    host = host,
                    tcpPort = tcpPort,
                    autoReconnect = autoReconnect,
                )
            }

            override fun disconnect() {
                ListenerPlaybackService.disconnect()
            }
        }

        val broadcastGateway = object : BroadcastGateway {
            override fun status(): PublisherStatus = AudioCaptureService.getStatus()

            override fun requestStartBroadcast(publisherName: String) {
                pendingPublisherName = publisherName
                ensurePermissionsAndLaunchMediaProjection()
            }

            override fun requestStopBroadcast() {
                pendingPublisherName = null
                startService(AudioCaptureService.buildStopIntent(this@MainActivity))
            }

            override fun disconnectListener(clientId: String): Boolean {
                return AudioCaptureService.disconnectListener(clientId)
            }
        }

        val vm = AudioHubViewModel(
            settingsStore = settingsStore,
            listenerGateway = listenerGateway,
            broadcastGateway = broadcastGateway,
            discoveryGateway = DiscoveryGateway { discoverWithMulticastLock() },
        )
        viewModel = vm

        wireListeners(vm)
        vm.addObserver(uiObserver)
        AudioCaptureService.addStatusListener(publisherStatusListener)
        ListenerPlaybackService.addStatusListener(statusListener)

        if (vm.state.mode == AppMode.LISTEN) {
            vm.refreshDiscovery()
        }
    }

    override fun onResume() {
        super.onResume()
        mainHandler.removeCallbacks(diagnosticPollTask)
        mainHandler.postDelayed(diagnosticPollTask, POLL_INTERVAL_MS)
    }

    override fun onPause() {
        mainHandler.removeCallbacks(diagnosticPollTask)
        super.onPause()
    }

    override fun onDestroy() {
        mainHandler.removeCallbacks(diagnosticPollTask)
        AudioCaptureService.removeStatusListener(publisherStatusListener)
        listenerStatusListener?.let { ListenerPlaybackService.removeStatusListener(it) }
        listenerStatusListener = null
        viewModel?.removeObserver(uiObserver)
        super.onDestroy()
    }

    private fun ensureListenerNotificationPermission() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            requestPermissions(
                arrayOf(Manifest.permission.POST_NOTIFICATIONS),
                REQ_CODE_LISTENER_NOTIFICATIONS,
            )
        }
    }

    private fun discoverWithMulticastLock(): List<DiscoveredPublisher> {
        val wifiManager = applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
        val lock = runCatching {
            wifiManager?.createMulticastLock("AudioHubDiscoveryLock")?.apply {
                setReferenceCounted(false)
                acquire()
            }
        }.getOrNull()

        return try {
            LanDiscoveryClient.discover()
        } finally {
            runCatching {
                if (lock != null && lock.isHeld) {
                    lock.release()
                }
            }
        }
    }

    private fun bindViews() {
        appVersionText = findViewById(R.id.appVersionText)
        val versionName = runCatching {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                packageManager.getPackageInfo(packageName, PackageManager.PackageInfoFlags.of(0)).versionName
            } else {
                @Suppress("DEPRECATION")
                packageManager.getPackageInfo(packageName, 0).versionName
            }
        }.getOrNull()
        appVersionText.text = formatAppVersion(versionName)

        modeRadioGroup = findViewById(R.id.modeRadioGroup)
        radioListenMode = findViewById(R.id.radioListenMode)
        radioBroadcastMode = findViewById(R.id.radioBroadcastMode)

        listenContainer = findViewById(R.id.listenContainer)
        broadcastContainer = findViewById(R.id.broadcastContainer)

        discoveredListView = findViewById(R.id.discoveredListView)
        discoveredEmptyText = findViewById(R.id.discoveredEmptyText)
        refreshDiscoveryButton = findViewById(R.id.refreshDiscoveryButton)
        hostEditText = findViewById(R.id.hostEditText)
        portEditText = findViewById(R.id.portEditText)
        profileRadioGroup = findViewById(R.id.profileRadioGroup)
        radioStableWifi = findViewById(R.id.radioStableWifi)
        radioLowLatency = findViewById(R.id.radioLowLatency)
        autoReconnectCheckBox = findViewById(R.id.autoReconnectCheckBox)
        volumeSeekBar = findViewById(R.id.volumeSeekBar)
        volumePercentText = findViewById(R.id.volumePercentText)
        connectToggleButton = findViewById(R.id.connectToggleButton)
        listenStatusText = findViewById(R.id.listenStatusText)
        listenStatsText = findViewById(R.id.listenStatsText)

        publisherNameEditText = findViewById(R.id.publisherNameEditText)
        broadcastEndpointText = findViewById(R.id.broadcastEndpointText)
        broadcastListenersText = findViewById(R.id.broadcastListenersText)
        connectedListenersListView = findViewById(R.id.connectedListenersListView)
        disconnectSelectedListenerButton = findViewById(R.id.disconnectSelectedListenerButton)
        broadcastToggleButton = findViewById(R.id.broadcastToggleButton)
        broadcastStatusText = findViewById(R.id.broadcastStatusText)

        discoveredAdapter = ArrayAdapter(
            this,
            android.R.layout.simple_list_item_1,
            mutableListOf(),
        )
        discoveredListView.adapter = discoveredAdapter
        discoveredListView.emptyView = discoveredEmptyText

        connectedListenersAdapter = ArrayAdapter(
            this,
            android.R.layout.simple_list_item_1,
            mutableListOf(),
        )
        connectedListenersListView.adapter = connectedListenersAdapter
    }

    private fun wireListeners(vm: AudioHubViewModel) {
        modeRadioGroup.setOnCheckedChangeListener { _, checkedId ->
            if (isRendering) return@setOnCheckedChangeListener
            when (checkedId) {
                R.id.radioListenMode -> vm.switchMode(AppMode.LISTEN)
                R.id.radioBroadcastMode -> vm.switchMode(AppMode.BROADCAST)
            }
        }

        refreshDiscoveryButton.setOnClickListener {
            vm.refreshDiscovery()
        }

        discoveredListView.setOnItemClickListener { _, _, position, _ ->
            vm.selectDiscoveredPublisher(position)
        }

        hostEditText.addTextChangedListener(SimpleTextWatcher { text ->
            if (!isRendering) vm.updateHostInput(text)
        })

        portEditText.addTextChangedListener(SimpleTextWatcher { text ->
            if (!isRendering) vm.updatePortInput(text)
        })

        profileRadioGroup.setOnCheckedChangeListener { _, checkedId ->
            if (isRendering) return@setOnCheckedChangeListener
            when (checkedId) {
                R.id.radioLowLatency -> vm.setBufferProfile(BufferProfile.LOW_LATENCY)
                R.id.radioStableWifi -> vm.setBufferProfile(BufferProfile.STABLE_WIFI)
            }
        }

        autoReconnectCheckBox.setOnCheckedChangeListener { _, isChecked ->
            if (!isRendering) vm.setAutoReconnect(isChecked)
        }

        volumeSeekBar.setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
            override fun onProgressChanged(seekBar: SeekBar?, progress: Int, fromUser: Boolean) {
                if (!isRendering && fromUser) {
                    vm.setVolumePercent(progress)
                }
            }

            override fun onStartTrackingTouch(seekBar: SeekBar?) = Unit
            override fun onStopTrackingTouch(seekBar: SeekBar?) = Unit
        })

        connectToggleButton.setOnClickListener {
            vm.toggleListenConnection()
        }

        publisherNameEditText.addTextChangedListener(SimpleTextWatcher { text ->
            if (!isRendering) vm.updatePublisherNameInput(text)
        })

        connectedListenersListView.setOnItemClickListener { _, _, position, _ ->
            if (position >= 0 && position < connectedListenersSnapshot.size) {
                val target = connectedListenersSnapshot[position]
                vm.disconnectListener(target.clientId)
            }
        }

        disconnectSelectedListenerButton.setOnClickListener {
            val pos = connectedListenersListView.checkedItemPosition
            if (pos != ListView.INVALID_POSITION && pos < connectedListenersSnapshot.size) {
                val target = connectedListenersSnapshot[pos]
                vm.disconnectListener(target.clientId)
            } else if (connectedListenersSnapshot.size == 1) {
                vm.disconnectListener(connectedListenersSnapshot[0].clientId)
            }
        }

        broadcastToggleButton.setOnClickListener {
            vm.toggleBroadcast()
        }
    }

    private fun renderState(state: AudioHubUiState) {
        isRendering = true
        try {
            // 1. Mutually exclusive mode switch
            if (state.mode == AppMode.LISTEN) {
                if (!radioListenMode.isChecked) radioListenMode.isChecked = true
                listenContainer.visibility = View.VISIBLE
                broadcastContainer.visibility = View.GONE
            } else {
                if (!radioBroadcastMode.isChecked) radioBroadcastMode.isChecked = true
                listenContainer.visibility = View.GONE
                broadcastContainer.visibility = View.VISIBLE
            }

            // 2. Listen panel
            refreshDiscoveryButton.isEnabled = !state.isScanning
            refreshDiscoveryButton.setText(
                if (state.isScanning) R.string.btn_scanning else R.string.btn_refresh,
            )

            val rows = state.discoveredPublishers.map { item ->
                "${item.publisherName} (${item.platform}) — ${item.host}:${item.tcpPort} [${item.listeners}/${item.maxListeners}]"
            }
            discoveredAdapter.clear()
            discoveredAdapter.addAll(rows)
            discoveredAdapter.notifyDataSetChanged()

            if (hostEditText.text.toString() != state.hostInput) {
                hostEditText.setText(state.hostInput)
                hostEditText.setSelection(hostEditText.text.length)
            }
            if (portEditText.text.toString() != state.portInput) {
                portEditText.setText(state.portInput)
                portEditText.setSelection(portEditText.text.length)
            }

            if (state.bufferProfile == BufferProfile.LOW_LATENCY) {
                if (!radioLowLatency.isChecked) radioLowLatency.isChecked = true
            } else {
                if (!radioStableWifi.isChecked) radioStableWifi.isChecked = true
            }

            if (autoReconnectCheckBox.isChecked != state.autoReconnect) {
                autoReconnectCheckBox.isChecked = state.autoReconnect
            }

            if (volumeSeekBar.progress != state.volumePercent) {
                volumeSeekBar.progress = state.volumePercent
            }
            volumePercentText.text = getString(R.string.volume_percent_fmt, state.volumePercent)

            val lStatus = state.listenerStatus
            val isListenerActive = lStatus.state != ListenerState.DISCONNECTED &&
                lStatus.state != ListenerState.ERROR
            connectToggleButton.setText(
                if (isListenerActive) R.string.btn_disconnect else R.string.btn_connect,
            )

            listenStatusText.text = when {
                state.validationMessage.isNotEmpty() && state.mode == AppMode.LISTEN ->
                    state.validationMessage
                lStatus.state == ListenerState.ERROR && lStatus.lastError.isNotEmpty() ->
                    "Error: ${lStatus.lastError}"
                lStatus.state == ListenerState.PLAYING ->
                    "Playing from ${lStatus.publisherName.ifEmpty { lStatus.host }} (${lStatus.host}:${lStatus.tcpPort})"
                lStatus.state == ListenerState.CONNECTED ->
                    "Connected to ${lStatus.publisherName.ifEmpty { lStatus.host }} — buffering..."
                lStatus.state == ListenerState.CONNECTING ->
                    "Connecting to ${lStatus.host}:${lStatus.tcpPort}..."
                else -> getString(R.string.status_idle_listen)
            }

            val jb = state.jitterBufferStats
            listenStatsText.text = getString(
                R.string.listen_stats_fmt,
                jb.bufferedFrames,
                jb.targetFrames,
                lStatus.packetsReceived,
                jb.lostPackets,
            )

            // 3. Broadcast panel
            val pStatus = state.publisherStatus
            val isBroadcasting = pStatus.state == PublisherState.PUBLISHING ||
                pStatus.state == PublisherState.STARTING
            publisherNameEditText.isEnabled = !isBroadcasting
            if (publisherNameEditText.text.toString() != state.publisherNameInput) {
                publisherNameEditText.setText(state.publisherNameInput)
                publisherNameEditText.setSelection(publisherNameEditText.text.length)
            }

            broadcastEndpointText.text = getString(
                R.string.broadcast_endpoint_fmt,
                state.localWifiIp,
                pStatus.tcpPort,
            )
            broadcastListenersText.text = getString(
                R.string.broadcast_listeners_fmt,
                pStatus.listenersCount,
                pStatus.maxListeners,
            )

            connectedListenersSnapshot = pStatus.listeners
            val listenerRows = pStatus.listeners.map { s ->
                val name = s.deviceName ?: s.client ?: "Listener"
                "$name (${s.peerIp}:${s.udpPort})"
            }
            connectedListenersAdapter.clear()
            connectedListenersAdapter.addAll(listenerRows)
            connectedListenersAdapter.notifyDataSetChanged()

            broadcastToggleButton.setText(
                if (isBroadcasting) R.string.btn_stop_broadcast else R.string.btn_start_broadcast,
            )
            broadcastStatusText.text = when {
                state.validationMessage.isNotEmpty() && state.mode == AppMode.BROADCAST ->
                    state.validationMessage
                pStatus.state == PublisherState.ERROR && pStatus.lastError.isNotEmpty() ->
                    "Broadcast error: ${pStatus.lastError}"
                pStatus.state == PublisherState.PUBLISHING ->
                    "Broadcasting \"${pStatus.publisherName}\" • Packets: ${pStatus.packetsSent}"
                pStatus.state == PublisherState.STARTING ->
                    "Starting system audio capture..."
                else -> getString(R.string.status_idle_broadcast)
            }
        } finally {
            isRendering = false
        }
    }

    private fun ensurePermissionsAndLaunchMediaProjection() {
        val missingPermissions = mutableListOf<String>()
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            missingPermissions.add(Manifest.permission.RECORD_AUDIO)
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            missingPermissions.add(Manifest.permission.POST_NOTIFICATIONS)
        }

        if (missingPermissions.isNotEmpty()) {
            requestPermissions(missingPermissions.toTypedArray(), REQ_CODE_PERMISSIONS)
            return
        }

        launchMediaProjectionConsent()
    }

    @Suppress("DEPRECATION")
    private fun launchMediaProjectionConsent() {
        val projectionManager =
            getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
        startActivityForResult(
            projectionManager.createScreenCaptureIntent(),
            REQ_CODE_MEDIA_PROJECTION,
        )
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode != REQ_CODE_PERMISSIONS) {
            return
        }
        val audioGranted =
            checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED
        if (!audioGranted) {
            pendingPublisherName = null
            broadcastStatusText.text = getString(R.string.error_record_audio_denied)
            return
        }
        launchMediaProjectionConsent()
    }

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != REQ_CODE_MEDIA_PROJECTION) {
            return
        }
        val nameToUse = pendingPublisherName
        pendingPublisherName = null

        if (resultCode != RESULT_OK || data == null) {
            broadcastStatusText.text = getString(R.string.error_media_projection_denied)
            return
        }

        val startIntent = AudioCaptureService.buildStartIntent(
            context = this,
            resultCode = resultCode,
            resultData = data,
            publisherName = nameToUse,
        )
        startForegroundService(startIntent)
    }

    private class SimpleTextWatcher(
        private val onChanged: (String) -> Unit,
    ) : TextWatcher {
        override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
        override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
        override fun afterTextChanged(s: Editable?) {
            onChanged(s?.toString().orEmpty())
        }
    }

}