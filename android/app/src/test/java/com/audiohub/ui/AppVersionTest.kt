package com.audiohub.ui

import org.junit.Assert.assertEquals
import org.junit.Test

class AppVersionTest {

    @Test
    fun formatAppVersionPrefixesVersionName() {
        assertEquals("v1.0.0", formatAppVersion("1.0.0"))
    }

    @Test
    fun formatAppVersionHandlesMissingVersionName() {
        assertEquals("", formatAppVersion(null))
        assertEquals("", formatAppVersion(""))
        assertEquals("", formatAppVersion("   "))
    }
}
