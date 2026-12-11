package com.audiohub.logging

import android.util.Log

/**
 * Lightweight JVM-safe structured logger wrapper for AudioHub Android components.
 *
 * Falls back cleanly to standard streams when running under local JUnit tests where
 * `android.util.Log` is stubbed.
 */
object AppLog {
    private const val ROOT_TAG = "AudioHub"

    fun d(component: String, message: String) {
        log(Log.DEBUG, component, message, null)
    }

    fun i(component: String, message: String) {
        log(Log.INFO, component, message, null)
    }

    fun w(component: String, message: String, throwable: Throwable? = null) {
        log(Log.WARN, component, message, throwable)
    }

    fun e(component: String, message: String, throwable: Throwable? = null) {
        log(Log.ERROR, component, message, throwable)
    }

    private fun log(priority: Int, component: String, message: String, throwable: Throwable?) {
        val tag = "$ROOT_TAG:$component"
        try {
            when (priority) {
                Log.DEBUG -> Log.d(tag, message)
                Log.INFO -> Log.i(tag, message)
                Log.WARN -> if (throwable != null) Log.w(tag, message, throwable) else Log.w(tag, message)
                else -> if (throwable != null) Log.e(tag, message, throwable) else Log.e(tag, message)
            }
        } catch (_: RuntimeException) {
            val level = when (priority) {
                Log.DEBUG -> "D"
                Log.INFO -> "I"
                Log.WARN -> "W"
                else -> "E"
            }
            System.err.println("[$level/$tag] $message")
            throwable?.printStackTrace(System.err)
        }
    }
}