package com.answerbit.helper

import java.net.URI

/**
 * 客户端轻量 URL 校验：服务端 shared/share_url.py 仍是最终判定。
 * 这里只做「是不是本平台公开分享链接」的本地拦截，避免把 canary/私有地址回传。
 */
object ShareUrl {
    private const val TRAILING = ".,;!?，。；！？、）】》」』\"'`"
    // 剪贴板里 URL 后面常紧跟中文/全角标点（如「…abc123。谢谢」），正则先截断，
    // 再由 normalize() 去掉尾部 ASCII 标点。
    private val URL_RE = Regex(
        "https://[^\\s<>\"'`\\p{IsHan}\\u3000-\\u303f\\uff00-\\uffef]+",
        RegexOption.IGNORE_CASE,
    )

    private val HOSTS: Map<String, List<String>> = mapOf(
        "deepseek" to listOf("deepseek.com"),
        "doubao" to listOf("doubao.com"),
        "qwen" to listOf("qianwen.com", "qianwen.my.cn"),
        "kimi" to listOf("kimi.com", "moonshot.cn"),
        "yuanbao" to listOf("yb.tencent.com", "yuanbao.tencent.com"),
    )

    private val PATHS: Map<String, Regex> = mapOf(
        "deepseek" to Regex("^/share/", RegexOption.IGNORE_CASE),
        "doubao" to Regex("^/thread/", RegexOption.IGNORE_CASE),
        "qwen" to Regex("^/share/", RegexOption.IGNORE_CASE),
        "kimi" to Regex("^/share/", RegexOption.IGNORE_CASE),
        "yuanbao" to Regex("^/s/", RegexOption.IGNORE_CASE),
    )

    private val PRIVATE_PATH = Regex("^/(?:chat|conversation|a/chat|c)/", RegexOption.IGNORE_CASE)

    private fun bareHost(host: String): String {
        val lower = host.lowercase().trimEnd('.')
        return if (lower.startsWith("www.")) lower.removePrefix("www.") else lower
    }

    private fun hostMatches(host: String, root: String): Boolean {
        val bare = bareHost(host)
        return bare == root || bare.endsWith(".$root")
    }

    fun platformFromUrl(raw: String): String {
        val uri = parse(raw) ?: return ""
        val host = uri.host ?: return ""
        return HOSTS.entries.firstOrNull { (_, roots) ->
            roots.any { hostMatches(host, it) }
        }?.key ?: ""
    }

    fun normalize(raw: String): String? {
        var value = raw.trim()
        while (value.isNotEmpty() && value.last() in TRAILING) value = value.dropLast(1)
        if (!value.startsWith("https://", ignoreCase = true)) return null
        val uri = parse(value) ?: return null
        if (!uri.scheme.equals("https", ignoreCase = true)) return null
        val host = uri.host?.lowercase()?.trimEnd('.') ?: return null
        if (host.isEmpty() || uri.userInfo != null) return null
        val path = uri.path?.ifEmpty { "/" } ?: "/"
        return try {
            URI("https", null, host, uri.port, path, uri.query, null).toASCIIString()
        } catch (_: Exception) {
            null
        }
    }

    private fun parse(raw: String): URI? = try {
        val value = raw.trim()
        if (!value.startsWith("https://", ignoreCase = true)) null else URI(value)
    } catch (_: Exception) {
        null
    }

    fun isPublicShareUrl(raw: String, platformCode: String = ""): Boolean {
        val normalized = normalize(raw) ?: return false
        val uri = parse(normalized) ?: return false
        val host = uri.host ?: return false
        val path = uri.path ?: "/"
        val code = platformCode.trim().lowercase()
        if (code.isNotEmpty() && code != "share" && code != "manual" && code != "unknown") {
            val roots = HOSTS[code] ?: return path.startsWith("/share/", ignoreCase = true)
            if (roots.none { hostMatches(host, it) }) return false
            val rule = PATHS[code] ?: return path.startsWith("/share/", ignoreCase = true)
            if (!rule.containsMatchIn(path)) return false
        } else {
            val detected = platformFromUrl(normalized)
            if (detected.isEmpty()) return path.startsWith("/share/", ignoreCase = true)
            val rule = PATHS[detected] ?: return false
            if (!rule.containsMatchIn(path)) return false
        }
        if (PRIVATE_PATH.containsMatchIn(path) && !path.contains("/share/", ignoreCase = true)) {
            return false
        }
        return true
    }

    fun extractHttpsUrls(text: String): List<String> {
        val out = LinkedHashSet<String>()
        for (match in URL_RE.findAll(text ?: "")) {
            val normalized = normalize(match.value) ?: continue
            out.add(normalized)
        }
        return out.toList()
    }

    fun firstShareUrl(text: String, platformCode: String = ""): String? =
        extractHttpsUrls(text).firstOrNull { isPublicShareUrl(it, platformCode) }

    fun normalizeBaseUrl(raw: String): String {
        var value = (raw ?: "").trim().trimEnd('/')
        while (value.endsWith("/api/farm", ignoreCase = true)) {
            value = value.dropLast("/api/farm".length).trimEnd('/')
        }
        return value
    }

    fun apiUrl(baseUrl: String, path: String): String {
        val base = normalizeBaseUrl(baseUrl)
        val suffix = if (path.startsWith("/")) path else "/$path"
        return "$base/api/farm$suffix"
    }

    fun maskToken(token: String): String {
        val value = (token ?: "").trim()
        if (value.isEmpty()) return ""
        if (value.length <= 8) return "****"
        return value.take(6) + "…" + value.takeLast(4)
    }
}
