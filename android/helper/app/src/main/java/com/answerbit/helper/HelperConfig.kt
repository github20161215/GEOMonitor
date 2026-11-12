package com.answerbit.helper

import android.content.Context

/** Helper 本地配置：server / device 明文，token 只存 Keystore 加密结果。 */
class HelperConfig(context: Context) {
    private val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    var serverBaseUrl: String
        get() = prefs.getString(KEY_SERVER, DEFAULT_SERVER) ?: DEFAULT_SERVER
        set(value) {
            prefs.edit().putString(KEY_SERVER, ShareUrl.normalizeBaseUrl(value)).apply()
        }

    var deviceId: String
        get() = prefs.getString(KEY_DEVICE, "") ?: ""
        set(value) {
            prefs.edit().putString(KEY_DEVICE, value.trim()).apply()
        }

    var deviceToken: String
        get() {
            val packed = prefs.getString(KEY_TOKEN, "") ?: ""
            return if (packed.isEmpty()) "" else KeystoreStore.decrypt(packed) ?: ""
        }
        set(value) {
            val trimmed = value.trim()
            if (trimmed.isEmpty()) return
            val packed = KeystoreStore.encrypt(trimmed)
            prefs.edit().putString(KEY_TOKEN, packed).apply()
        }

    fun save(serverBaseUrl: String, deviceId: String, token: String) {
        this.serverBaseUrl = serverBaseUrl
        this.deviceId = deviceId
        this.deviceToken = token
    }

    fun hasToken(): Boolean = deviceToken.isNotEmpty()

    fun maskedToken(): String = ShareUrl.maskToken(deviceToken)

    fun setCanaryHash(jobId: String, hash: String) {
        if (jobId.isBlank()) {
            prefs.edit().putString(KEY_CANARY_LATEST, hash).apply()
            return
        }
        prefs.edit()
            .putString(canaryKey(jobId), hash)
            .putString(KEY_CANARY_LATEST, hash)
            .apply()
    }

    fun canaryHash(jobId: String): String {
        if (jobId.isNotBlank()) {
            val direct = prefs.getString(canaryKey(jobId), "") ?: ""
            if (direct.isNotEmpty()) return direct
        }
        return prefs.getString(KEY_CANARY_LATEST, "") ?: ""
    }

    private fun canaryKey(jobId: String) = KEY_CANARY_PREFIX + jobId.take(64)

    companion object {
        private const val PREFS = "answerbit_helper"
        private const val KEY_SERVER = "server_base_url"
        private const val KEY_DEVICE = "device_id"
        private const val KEY_TOKEN = "device_token_enc"
        private const val KEY_CANARY_LATEST = "canary_hash_latest"
        private const val KEY_CANARY_PREFIX = "canary_hash_"
        const val DEFAULT_SERVER = "https://geo.zs-sy.com/geomonitor"
        const val HELPER_VERSION = "0.2.0"
    }
}
