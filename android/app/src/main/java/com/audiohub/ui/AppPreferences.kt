package com.audiohub.ui

import android.content.Context
import android.content.SharedPreferences
import com.audiohub.listener.BufferProfile
import com.audiohub.protocol.ProtocolConstants
import com.audiohub.service.PublisherEngine

/** Mutually exclusive operating modes of a single AudioHub application instance. */
enum class AppMode {
    LISTEN,
    BROADCAST,
}

/** Validated user settings persisted across AudioHub launches. */
data class UserSettings(
    val mode: AppMode,
    val publisherName: String,
    val lastHost: String,
    val lastTcpPort: Int,
    val bufferProfile: BufferProfile,
    val autoReconnect: Boolean,
    val volume: Float,
    val powerSavingMode: Boolean,
) {
    companion object {
        const val MIN_VOLUME: Float = 0.0f
        const val MAX_VOLUME: Float = 2.0f

        fun defaults(
            defaultPublisherName: String = PublisherEngine.resolveDefaultDeviceName(),
        ): UserSettings {
            val cleanDefaultName = defaultPublisherName.trim().ifEmpty { "Android" }
            return UserSettings(
                mode = AppMode.LISTEN,
                publisherName = cleanDefaultName,
                lastHost = "",
                lastTcpPort = ProtocolConstants.DEFAULT_CONTROL_PORT,
                bufferProfile = BufferProfile.STABLE_WIFI,
                autoReconnect = true,
                volume = 1.0f,
                powerSavingMode = true,
            )
        }

        fun sanitized(
            modeName: String?,
            publisherName: String?,
            defaultPublisherName: String = PublisherEngine.resolveDefaultDeviceName(),
            lastHost: String?,
            lastTcpPort: Int,
            bufferProfileName: String?,
            autoReconnect: Boolean,
            volume: Float,
            powerSavingMode: Boolean = true,
        ): UserSettings {
            val resolvedMode = modeName
                ?.trim()
                ?.let { raw -> AppMode.entries.firstOrNull { it.name.equals(raw, ignoreCase = true) } }
                ?: AppMode.LISTEN

            val fallbackName = defaultPublisherName.trim().ifEmpty { "Android" }
            val resolvedName = publisherName?.trim()?.takeIf { it.isNotEmpty() } ?: fallbackName

            val resolvedHost = lastHost?.trim().orEmpty()
            val resolvedPort = if (lastTcpPort in 1..65535) {
                lastTcpPort
            } else {
                ProtocolConstants.DEFAULT_CONTROL_PORT
            }

            val resolvedProfile = bufferProfileName
                ?.trim()
                ?.let { raw ->
                    BufferProfile.entries.firstOrNull { it.name.equals(raw, ignoreCase = true) }
                }
                ?: BufferProfile.STABLE_WIFI

            val resolvedVolume = if (volume.isNaN() || volume.isInfinite()) {
                1.0f
            } else {
                volume.coerceIn(MIN_VOLUME, MAX_VOLUME)
            }

            return UserSettings(
                mode = resolvedMode,
                publisherName = resolvedName,
                lastHost = resolvedHost,
                lastTcpPort = resolvedPort,
                bufferProfile = resolvedProfile,
                autoReconnect = autoReconnect,
                volume = resolvedVolume,
                powerSavingMode = powerSavingMode,
            )
        }
    }
}

/** Persistence abstraction for user preferences so UI logic stays JVM-testable. */
interface SettingsStore {
    fun load(): UserSettings
    fun save(settings: UserSettings)
}

/** In-memory [SettingsStore] implementation for unit testing. */
class InMemorySettingsStore(
    defaultPublisherName: String = "Android",
) : SettingsStore {
    @Volatile
    private var current: UserSettings = UserSettings.defaults(defaultPublisherName)

    override fun load(): UserSettings = current

    override fun save(settings: UserSettings) {
        current = settings
    }
}

/** Android [SharedPreferences]-backed [SettingsStore]. */
class SharedPreferencesSettingsStore(
    context: Context,
    private val defaultPublisherName: String = PublisherEngine.resolveDefaultDeviceName(),
) : SettingsStore {

    companion object {
        private const val PREFS_NAME = "audiohub_user_settings"
        private const val KEY_MODE = "mode"
        private const val KEY_PUBLISHER_NAME = "publisher_name"
        private const val KEY_LAST_HOST = "last_host"
        private const val KEY_LAST_TCP_PORT = "last_tcp_port"
        private const val KEY_BUFFER_PROFILE = "buffer_profile"
        private const val KEY_AUTO_RECONNECT = "auto_reconnect"
        private const val KEY_VOLUME = "volume"
        private const val KEY_POWER_SAVING_MODE = "power_saving_mode"
    }

    private val prefs: SharedPreferences =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    override fun load(): UserSettings {
        return UserSettings.sanitized(
            modeName = prefs.getString(KEY_MODE, null),
            publisherName = prefs.getString(KEY_PUBLISHER_NAME, null),
            defaultPublisherName = defaultPublisherName,
            lastHost = prefs.getString(KEY_LAST_HOST, ""),
            lastTcpPort = prefs.getInt(KEY_LAST_TCP_PORT, ProtocolConstants.DEFAULT_CONTROL_PORT),
            bufferProfileName = prefs.getString(KEY_BUFFER_PROFILE, null),
            autoReconnect = prefs.getBoolean(KEY_AUTO_RECONNECT, true),
            volume = prefs.getFloat(KEY_VOLUME, 1.0f),
            powerSavingMode = prefs.getBoolean(KEY_POWER_SAVING_MODE, true),
        )
    }

    override fun save(settings: UserSettings) {
        prefs.edit()
            .putString(KEY_MODE, settings.mode.name)
            .putString(KEY_PUBLISHER_NAME, settings.publisherName)
            .putString(KEY_LAST_HOST, settings.lastHost)
            .putInt(KEY_LAST_TCP_PORT, settings.lastTcpPort)
            .putString(KEY_BUFFER_PROFILE, settings.bufferProfile.name)
            .putBoolean(KEY_AUTO_RECONNECT, settings.autoReconnect)
            .putFloat(KEY_VOLUME, settings.volume)
            .putBoolean(KEY_POWER_SAVING_MODE, settings.powerSavingMode)
            .apply()
    }
}