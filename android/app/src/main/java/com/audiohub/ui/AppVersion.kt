package com.audiohub.ui

/** Formats the Android package version name for display next to the app title. */
internal fun formatAppVersion(versionName: String?): String {
    if (versionName.isNullOrBlank()) {
        return ""
    }
    return "v$versionName"
}
