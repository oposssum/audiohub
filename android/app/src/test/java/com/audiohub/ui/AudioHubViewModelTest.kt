package com.audiohub.ui

import com.audiohub.listener.BufferProfile
import com.audiohub.listener.DiscoveredPublisher
import com.audiohub.listener.JitterBufferStats
import com.audiohub.listener.ListenerState
import com.audiohub.listener.ListenerStatus
import com.audiohub.protocol.ProtocolConstants
import com.audiohub.service.PublisherState
import com.audiohub.service.PublisherStatus
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.UUID

class AudioHubViewModelTest {

    private class FakeListenerGateway : ListenerGateway {
        var connectedHost: String? = null
        var connectedPort: Int = 0
        var lastAutoReconnect: Boolean = false
        var disconnectCalls: Int = 0
        var activeProfile: BufferProfile = BufferProfile.STABLE_WIFI
        var lastVolume: Float = 1.0f
        var currentStatus = ListenerStatus(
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
        var bufferStats = JitterBufferStats(
            bufferedFrames = 0,
            targetFrames = 20,
            maxFrames = 60,
            ready = false,
            lostPackets = 0L,
            lateOrDuplicatePackets = 0L,
            overflowDrops = 0L,
            underruns = 0L,
            driftSamplesInserted = 0L,
            driftSamplesDropped = 0L,
        )

        override fun status(): ListenerStatus = currentStatus

        override fun bufferStats(): JitterBufferStats = bufferStats

        override fun setBufferProfile(profile: BufferProfile) {
            activeProfile = profile
            bufferStats = bufferStats.copy(
                targetFrames = profile.targetFrames,
                maxFrames = profile.maxFrames,
            )
        }

        override fun setAutoReconnect(enabled: Boolean) {
            lastAutoReconnect = enabled
            currentStatus = currentStatus.copy(autoReconnect = enabled)
        }

        override fun setVolume(volume: Float) {
            lastVolume = volume
        }

        override fun connect(host: String, tcpPort: Int, autoReconnect: Boolean) {
            connectedHost = host
            connectedPort = tcpPort
            lastAutoReconnect = autoReconnect
            currentStatus = currentStatus.copy(
                state = ListenerState.CONNECTING,
                host = host,
                tcpPort = tcpPort,
                autoReconnect = autoReconnect,
                lastError = "",
            )
        }

        override fun disconnect() {
            disconnectCalls++
            currentStatus = currentStatus.copy(
                state = ListenerState.DISCONNECTED,
                streamId = null,
                localUdpPort = 0,
            )
        }
    }

    private class FakeBroadcastGateway : BroadcastGateway {
        var startRequests: Int = 0
        var lastRequestedName: String? = null
        var stopRequests: Int = 0
        var currentStatus = PublisherStatus(
            state = PublisherState.IDLE,
            streamId = null,
            publisherName = "Pixel 8",
            localIp = "192.168.1.25",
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

        override fun status(): PublisherStatus = currentStatus

        override fun requestStartBroadcast(publisherName: String) {
            startRequests++
            lastRequestedName = publisherName
            currentStatus = currentStatus.copy(
                state = PublisherState.PUBLISHING,
                streamId = UUID.randomUUID().toString(),
                publisherName = publisherName,
            )
        }

        override fun requestStopBroadcast() {
            stopRequests++
            currentStatus = currentStatus.copy(
                state = PublisherState.IDLE,
                streamId = null,
                listenersCount = 0,
                listeners = emptyList(),
            )
        }

        override fun disconnectListener(clientId: String): Boolean {
            val updated = currentStatus.listeners.filterNot { it.clientId == clientId }
            currentStatus = currentStatus.copy(
                listenersCount = updated.size,
                listeners = updated,
            )
            return true
        }
    }

    @Test
    fun switchMode_enforcesMutuallyExclusiveSessionsAndPersistsMode() {
        val store = InMemorySettingsStore(defaultPublisherName = "Pixel 8")
        val listener = FakeListenerGateway()
        val broadcast = FakeBroadcastGateway()

        val vm = AudioHubViewModel(
            settingsStore = store,
            listenerGateway = listener,
            broadcastGateway = broadcast,
            discoveryGateway = DiscoveryGateway { emptyList() },
            localIpProvider = { "192.168.1.25" },
            discoveryExecutor = { task -> task.run() },
        )

        vm.updateHostInput("192.168.1.99")
        vm.updatePortInput("45800")
        vm.toggleListenConnection()
        assertEquals("192.168.1.99", listener.connectedHost)
        assertEquals(ListenerState.CONNECTING, vm.state.listenerStatus.state)

        // Switching to BROADCAST must stop active Listener
        vm.switchMode(AppMode.BROADCAST)
        assertEquals(AppMode.BROADCAST, vm.state.mode)
        assertEquals(1, listener.disconnectCalls)
        assertEquals(AppMode.BROADCAST, store.load().mode)

        // Start broadcast, then switch back to LISTEN -> must stop active Broadcast
        vm.updatePublisherNameInput("LivingRoomPhone")
        vm.toggleBroadcast()
        assertEquals(1, broadcast.startRequests)
        assertEquals("LivingRoomPhone", broadcast.lastRequestedName)
        assertEquals(PublisherState.PUBLISHING, vm.state.publisherStatus.state)

        vm.switchMode(AppMode.LISTEN)
        assertEquals(AppMode.LISTEN, vm.state.mode)
        assertEquals(1, broadcast.stopRequests)
        assertEquals(PublisherState.IDLE, vm.state.publisherStatus.state)
        assertEquals("LivingRoomPhone", store.load().publisherName)
    }

    @Test
    fun listenDiscoveryAndControls_populateFieldsValidatePortAndPersistSettings() {
        val store = InMemorySettingsStore(defaultPublisherName = "Pixel 8")
        val listener = FakeListenerGateway()
        val broadcast = FakeBroadcastGateway()

        val discoveredItem = DiscoveredPublisher(
            streamId = UUID.randomUUID(),
            publisherName = "DESKTOP-MAIN",
            platform = "windows",
            host = "192.168.1.10",
            tcpPort = 45800,
            listeners = 2,
            maxListeners = 5,
        )

        val vm = AudioHubViewModel(
            settingsStore = store,
            listenerGateway = listener,
            broadcastGateway = broadcast,
            discoveryGateway = DiscoveryGateway { listOf(discoveredItem) },
            localIpProvider = { "192.168.1.25" },
            discoveryExecutor = { task -> task.run() },
        )

        vm.refreshDiscovery()
        assertEquals(1, vm.state.discoveredPublishers.size)
        assertFalse(vm.state.isScanning)

        vm.selectDiscoveredPublisher(0)
        assertEquals("192.168.1.10", vm.state.hostInput)
        assertEquals("45800", vm.state.portInput)

        vm.setBufferProfile(BufferProfile.LOW_LATENCY)
        vm.setAutoReconnect(false)
        vm.setVolumePercent(150)

        assertEquals(BufferProfile.LOW_LATENCY, listener.activeProfile)
        assertEquals(1.5f, listener.lastVolume, 0.0001f)
        assertEquals(150, vm.state.volumePercent)

        // Invalid port prevents connection
        vm.updatePortInput("70000")
        vm.toggleListenConnection()
        assertEquals(ListenerState.DISCONNECTED, vm.state.listenerStatus.state)
        assertTrue(vm.state.validationMessage.contains("Port"))

        // Valid port connects and persists settings
        vm.updatePortInput("45800")
        vm.toggleListenConnection()
        assertEquals("192.168.1.10", listener.connectedHost)
        assertEquals(ListenerState.CONNECTING, vm.state.listenerStatus.state)

        val persisted = store.load()
        assertEquals("192.168.1.10", persisted.lastHost)
        assertEquals(45800, persisted.lastTcpPort)
        assertEquals(BufferProfile.LOW_LATENCY, persisted.bufferProfile)
        assertFalse(persisted.autoReconnect)
        assertEquals(1.5f, persisted.volume, 0.0001f)
    }

    @Test
    fun broadcastStatusUpdates_reflectLiveListenerCountAndEndpoint() {
        val store = InMemorySettingsStore(defaultPublisherName = "Pixel 8")
        val listener = FakeListenerGateway()
        val broadcast = FakeBroadcastGateway()

        val vm = AudioHubViewModel(
            settingsStore = store,
            listenerGateway = listener,
            broadcastGateway = broadcast,
            discoveryGateway = DiscoveryGateway { emptyList() },
            localIpProvider = { "192.168.1.88" },
            discoveryExecutor = { task -> task.run() },
        )

        vm.switchMode(AppMode.BROADCAST)
        assertEquals("192.168.1.88", vm.state.localWifiIp)

        vm.onPublisherStatusUpdated(
            broadcast.currentStatus.copy(
                state = PublisherState.PUBLISHING,
                localIp = "192.168.1.88",
                listenersCount = 3,
            ),
        )

        assertEquals(3, vm.state.publisherStatus.listenersCount)
        assertEquals(5, vm.state.publisherStatus.maxListeners)
    }

    @Test
    fun switchModeToListen_autoTriggersDiscovery() {
        val store = InMemorySettingsStore(defaultPublisherName = "Pixel 8").apply {
            save(load().copy(mode = AppMode.BROADCAST))
        }
        var discoverCalls = 0
        val vm = AudioHubViewModel(
            settingsStore = store,
            listenerGateway = FakeListenerGateway(),
            broadcastGateway = FakeBroadcastGateway(),
            discoveryGateway = DiscoveryGateway {
                discoverCalls++
                emptyList()
            },
            localIpProvider = { "192.168.1.25" },
            isCellularOnlyProvider = { false },
            discoveryExecutor = { task -> task.run() },
        )

        assertEquals(0, discoverCalls)
        vm.switchMode(AppMode.LISTEN)
        assertEquals(1, discoverCalls)
    }

    @Test
    fun refreshDiscovery_showsWifiWarningAndSkipsScanWhenCellularOnly() {
        val store = InMemorySettingsStore(defaultPublisherName = "Pixel 8")
        var discoverCalls = 0
        val vm = AudioHubViewModel(
            settingsStore = store,
            listenerGateway = FakeListenerGateway(),
            broadcastGateway = FakeBroadcastGateway(),
            discoveryGateway = DiscoveryGateway {
                discoverCalls++
                emptyList()
            },
            localIpProvider = { "10.120.44.12" },
            isCellularOnlyProvider = { true },
            discoveryExecutor = { task -> task.run() },
        )

        vm.refreshDiscovery()

        assertEquals(0, discoverCalls)
        assertFalse(vm.state.isScanning)
        assertTrue(vm.state.discoveredPublishers.isEmpty())
        assertTrue(
            "Expected Wi-Fi warning, got: ${vm.state.validationMessage}",
            vm.state.validationMessage.contains("Wi-Fi", ignoreCase = true),
        )
    }
}