package com.answerbit.helper

/** 同一前台会话 30 秒内只发一次 foreground 心跳；无定时器、无后台服务。 */
class ForegroundHeartbeatGate(private val minIntervalMs: Long = 30_000L) {
    private var lastSentAtMs: Long? = null

    fun shouldSend(nowMs: Long): Boolean {
        val last = lastSentAtMs
        if (last != null && nowMs - last < minIntervalMs) return false
        lastSentAtMs = nowMs
        return true
    }
}
