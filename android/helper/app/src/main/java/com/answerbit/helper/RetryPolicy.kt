package com.answerbit.helper

enum class QueueAction { REMOVE, KEEP, KEEP_AND_INCREMENT }

/**
 * 服务端状态 → 本地队列动作。
 * retry_later/in_progress/orphan 保留队列项，但不算一次处理失败；
 * retryable 是真实处理失败，本地 attempts + 1。
 */
object RetryPolicy {
    fun actionFor(status: String, reason: String = ""): QueueAction = when (status) {
        "accepted", "duplicate", "rejected" -> QueueAction.REMOVE
        "retryable" -> QueueAction.KEEP_AND_INCREMENT
        // 同一 job 被其他事件占用：保留队列，但要计入 attempts，避免无限自动重试。
        "in_progress" -> if (reason == "job_processing_by_other_event") {
            QueueAction.KEEP_AND_INCREMENT
        } else {
            QueueAction.KEEP
        }
        else -> QueueAction.KEEP // retry_later / 其他 in_progress / orphan / unknown
    }
}
