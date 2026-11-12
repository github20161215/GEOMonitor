package com.answerbit.helper

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject

data class PendingEvent(
    val idempotencyKey: String,
    val jobId: String,
    val shareUrl: String,
    val platformCode: String,
    val source: String,
    val canaryHash: String,
    /** 首次 CAPTURE/ACTION_SEND 读到 URL 的时间；重试必须原样发送。 */
    val capturedAt: String,
    /** 写入本地队列的时间；旧队列没有 capturedAt 时的回退值。 */
    val queuedAt: String,
    val attempts: Int,
    val lastError: String,
)

/** 纯 Kotlin/JSON 编解码，便于 JVM 单元测试；Android 端用 org.json 内置实现。 */
object QueueCodec {
    fun encode(items: List<PendingEvent>): String {
        val array = JSONArray()
        for (item in items) {
            array.put(JSONObject().apply {
                put("idempotency_key", item.idempotencyKey)
                put("job_id", item.jobId)
                put("share_url", item.shareUrl)
                put("platform_code", item.platformCode)
                put("source", item.source)
                put("canary_hash", item.canaryHash)
                put("captured_at", item.capturedAt)
                put("queued_at", item.queuedAt)
                put("attempts", item.attempts)
                put("last_error", item.lastError)
            })
        }
        return array.toString()
    }

    fun decode(raw: String): List<PendingEvent> {
        if (raw.isBlank()) return emptyList()
        return try {
            val array = JSONArray(raw)
            buildList {
                for (i in 0 until array.length()) {
                    val obj = array.optJSONObject(i) ?: continue
                    val key = obj.optString("idempotency_key", "")
                    val url = obj.optString("share_url", "")
                    if (key.isBlank() || url.isBlank()) continue
                    val legacyCreatedAt = obj.optString("created_at", "")
                    var capturedAt = obj.optString("captured_at", "")
                    var queuedAt = obj.optString("queued_at", "")
                    // 旧队列只有 created_at：先回退到 queued_at，再回退到 created_at。
                    if (capturedAt.isBlank()) {
                        capturedAt = queuedAt.ifBlank { legacyCreatedAt }
                    }
                    if (queuedAt.isBlank()) {
                        queuedAt = legacyCreatedAt.ifBlank { capturedAt }
                    }
                    add(PendingEvent(
                        idempotencyKey = key,
                        jobId = obj.optString("job_id", ""),
                        shareUrl = url,
                        platformCode = obj.optString("platform_code", ""),
                        source = obj.optString("source", "clipboard"),
                        canaryHash = obj.optString("canary_hash", ""),
                        capturedAt = capturedAt,
                        queuedAt = queuedAt,
                        attempts = obj.optInt("attempts", 0),
                        lastError = obj.optString("last_error", ""),
                    ))
                }
            }
        } catch (_: Exception) {
            emptyList()
        }
    }
}

class FailureQueue(context: Context) {
    private val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun list(): List<PendingEvent> = QueueCodec.decode(prefs.getString(KEY, "") ?: "")

    fun add(event: PendingEvent): Boolean {
        val items = list().toMutableList()
        if (items.any { it.idempotencyKey == event.idempotencyKey }) return false
        items.add(event)
        persist(items)
        return true
    }

    fun remove(idempotencyKey: String) {
        persist(list().filterNot { it.idempotencyKey == idempotencyKey })
    }

    fun incrementAttempt(idempotencyKey: String, error: String) {
        persist(list().map {
            if (it.idempotencyKey == idempotencyKey) {
                it.copy(attempts = it.attempts + 1, lastError = error.take(200))
            } else {
                it
            }
        })
    }

    /** retry_later/in_progress/orphan 只更新错误说明，不算一次处理失败。 */
    fun setError(idempotencyKey: String, error: String) {
        persist(list().map {
            if (it.idempotencyKey == idempotencyKey) {
                it.copy(lastError = error.take(200))
            } else {
                it
            }
        })
    }

    fun count(): Int = list().size

    private fun persist(items: List<PendingEvent>) {
        prefs.edit().putString(KEY, QueueCodec.encode(items)).apply()
    }

    companion object {
        private const val PREFS = "answerbit_helper_queue"
        private const val KEY = "pending_events"
        const val MAX_AUTO_ATTEMPTS = 10
    }
}
