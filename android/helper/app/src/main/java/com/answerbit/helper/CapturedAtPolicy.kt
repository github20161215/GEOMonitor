package com.answerbit.helper

/** 重试时选择 capturedAt：原始值 > 入队时间 > 当前时间（兼容极旧队列）。 */
object CapturedAtPolicy {
    fun resolve(capturedAt: String, queuedAt: String, fallbackNow: () -> String): String {
        if (capturedAt.isNotBlank()) return capturedAt
        if (queuedAt.isNotBlank()) return queuedAt
        return fallbackNow()
    }
}
