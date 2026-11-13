package com.answerbit.helper

import java.net.URI
import java.net.URLDecoder

/** 扫码结果：绑定码、采集链接或无效内容。 */
sealed class ScanTarget {
    /** answerbit://enroll 或 helper-enroll 链接，直接兑换绑定码。 */
    data class Enroll(val code: String, val server: String) : ScanTarget()

    /** collect.html?token=...，先向服务端换取一次性绑定码再绑定。 */
    data class CollectLink(val token: String, val server: String) : ScanTarget()

    data class Invalid(val reason: String) : ScanTarget()
}

/**
 * 解析扫码内容。纯 JVM 实现，方便单元测试；不依赖 android.net.Uri。
 */
object ScanPayload {
    private val BARE_CODE = Regex("^[A-Za-z0-9_-]{16,128}$")

    fun parse(raw: String, defaultServer: String = ""): ScanTarget {
        val text = (raw ?: "").trim()
        if (text.isEmpty()) return ScanTarget.Invalid("二维码内容为空")
        val fallback = normalizeServer(defaultServer).ifBlank { "https://geo.zs-sy.com" }

        if (text.startsWith("answerbit://", ignoreCase = true)) {
            val uri = runCatching { URI(text) }.getOrNull()
                ?: return ScanTarget.Invalid("绑定链接格式不正确")
            val code = queryParam(uri, "code")
            if (code.isBlank()) return ScanTarget.Invalid("绑定链接缺少 code")
            val server = queryParam(uri, "server").ifBlank { fallback }
            return ScanTarget.Enroll(code, normalizeServer(server))
        }

        if (text.startsWith("https://", ignoreCase = true)) {
            val uri = runCatching { URI(text) }.getOrNull()
                ?: return ScanTarget.Invalid("链接格式不正确")
            val path = uri.path ?: ""
            if (path.contains("/helper-enroll")) {
                val code = queryParam(uri, "code")
                if (code.isBlank()) return ScanTarget.Invalid("绑定链接缺少 code")
                return ScanTarget.Enroll(code, serverFromUri(uri))
            }
            if (path.contains("/collect.html") || path.contains("/collect-share/")) {
                val token = queryParam(uri, "token").ifBlank {
                    path.substringAfter("/collect-share/", "").substringBefore("/")
                }
                if (token.isBlank()) return ScanTarget.Invalid("采集链接缺少 token")
                return ScanTarget.CollectLink(token, serverFromUri(uri))
            }
            val token = queryParam(uri, "token")
            if (token.isNotBlank()) {
                return ScanTarget.CollectLink(token, serverFromUri(uri))
            }
            return ScanTarget.Invalid("不是 AnswerBit 采集页或绑定链接")
        }

        if (BARE_CODE.matches(text)) {
            return ScanTarget.Enroll(text, fallback)
        }
        return ScanTarget.Invalid("未识别到有效的采集链接或绑定码")
    }

    private fun serverFromUri(uri: URI): String {
        val scheme = (uri.scheme ?: "https").lowercase()
        val host = uri.host ?: return ""
        val port = if (uri.port > 0) ":${uri.port}" else ""
        val path = uri.path ?: ""
        val prefix = if (path.contains("/app/")) path.substringBefore("/app/") else ""
        return normalizeServer("$scheme://$host$port$prefix")
    }

    private fun normalizeServer(raw: String): String {
        var value = (raw ?: "").trim().trimEnd('/')
        while (value.endsWith("/api/farm", ignoreCase = true)) {
            value = value.dropLast("/api/farm".length).trimEnd('/')
        }
        return value
    }

    private fun queryParam(uri: URI, name: String): String {
        val query = uri.rawQuery ?: return ""
        for (part in query.split("&")) {
            val idx = part.indexOf('=')
            val key = if (idx >= 0) part.substring(0, idx) else part
            if (key != name) continue
            val value = if (idx >= 0) part.substring(idx + 1) else ""
            return runCatching { URLDecoder.decode(value, "UTF-8") }.getOrDefault(value)
        }
        return ""
    }
}
