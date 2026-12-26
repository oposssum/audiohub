package com.audiohub.ui

import com.audiohub.listener.BufferProfile
import com.audiohub.protocol.ProtocolConstants
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class AppPreferencesTest {

    @Test
    fun defaultsAndValidation_enforceBoundsAndFallbacks() {
        val defaults = UserSettings.defaults(defaultPublisherName = "Pixel 8")
        assertEquals(AppMode.LISTEN, defaults.mode)
        assertEquals("Pixel 8", defaults.publisherName)
        assertEquals("", defaults.lastHost)
        assertEquals(ProtocolConstants.DEFAULT_CONTROL_PORT, defaults.lastTcpPort)
        assertEquals(BufferProfile.STABLE_WIFI, defaults.bufferProfile)
        assertTrue(defaults.autoReconnect)
        assertEquals(1.0f, defaults.volume, 0.0001f)
        assertTrue(defaults.powerSavingMode)

        val sanitized = UserSettings.sanitized(
            modeName = "INVALID_MODE",
            publisherName = "   ",
            defaultPublisherName = "FallbackDevice",
            lastHost = "  192.168.1.50  ",
            lastTcpPort = 99_999,
            bufferProfileName = "UNKNOWN",
            autoReconnect = false,
            volume = 5.5f,
        )
        assertEquals(AppMode.LISTEN, sanitized.mode)
        assertEquals("FallbackDevice", sanitized.publisherName)
        assertEquals("192.168.1.50", sanitized.lastHost)
        assertEquals(ProtocolConstants.DEFAULT_CONTROL_PORT, sanitized.lastTcpPort)
        assertEquals(BufferProfile.STABLE_WIFI, sanitized.bufferProfile)
        assertFalse(sanitized.autoReconnect)
        assertEquals(2.0f, sanitized.volume, 0.0001f)
    }

    @Test
    fun inMemorySettingsStore_roundTripPersistsAllFields() {
        val store = InMemorySettingsStore(defaultPublisherName = "DefaultPhone")
        val initial = store.load()
        assertEquals(AppMode.LISTEN, initial.mode)
        assertEquals("DefaultPhone", initial.publisherName)

        val updated = UserSettings(
            mode = AppMode.BROADCAST,
            publisherName = "Studio Android",
            lastHost = "10.0.0.15",
            lastTcpPort = 45810,
            bufferProfile = BufferProfile.LOW_LATENCY,
            autoReconnect = false,
            volume = 1.45f,
            powerSavingMode = false,
        )
        store.save(updated)

        assertEquals(updated, store.load())
    }
}