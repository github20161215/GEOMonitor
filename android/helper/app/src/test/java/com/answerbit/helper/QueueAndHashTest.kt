package com.answerbit.helper

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class QueueAndHashTest {

    @Test
    fun sha256MatchesKnownVector() {
        assertEquals(
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            Hashes.sha256Hex("abc"),
        )
    }

    @Test
    fun queueCodecRoundTripsCapturedAtAndQueuedAt() {
        val events = listOf(
            PendingEvent(
                idempotencyKey = "idem-1",
                jobId = "job-1",
                shareUrl = "https://chat.deepseek.com/share/abc",
                platformCode = "deepseek",
                source = "clipboard",
                canaryHash = "a".repeat(64),
                capturedAt = "2026-11-11T20:00:00+08:00",
                queuedAt = "2026-11-11T20:00:05+08:00",
                attempts = 2,
                lastError = "network",
            )
        )
        val decoded = QueueCodec.decode(QueueCodec.encode(events))
        assertEquals(1, decoded.size)
        assertEquals(events[0], decoded[0])
        assertEquals("2026-11-11T20:00:00+08:00", decoded[0].capturedAt)
    }

    @Test
    fun legacyQueueFallsBackToQueuedAtWhenCapturedAtMissing() {
        val legacy = """[{"idempotency_key":"old","share_url":"https://chat.deepseek.com/share/x",""" +
            """"queued_at":"2026-11-11T20:00:05+08:00","attempts":0}]"""
        val decoded = QueueCodec.decode(legacy)
        assertEquals(1, decoded.size)
        assertEquals("2026-11-11T20:00:05+08:00", decoded[0].capturedAt)
    }

    @Test
    fun oldestQueueFallsBackToCreatedAt() {
        val legacy = """[{"idempotency_key":"old","share_url":"https://chat.deepseek.com/share/x",""" +
            """"created_at":"2026-11-11T19:00:00+08:00","attempts":1}]"""
        val decoded = QueueCodec.decode(legacy)
        assertEquals(1, decoded.size)
        assertEquals("2026-11-11T19:00:00+08:00", decoded[0].capturedAt)
        assertEquals("2026-11-11T19:00:00+08:00", decoded[0].queuedAt)
    }

    @Test
    fun capturedAtPolicyKeepsOriginalValueOnRetry() {
        assertEquals("captured-original",
            CapturedAtPolicy.resolve("captured-original", "queued-later") { "now" })
        assertEquals("queued-later",
            CapturedAtPolicy.resolve("", "queued-later") { "now" })
        assertEquals("now",
            CapturedAtPolicy.resolve("", "") { "now" })
    }

    @Test
    fun retryPolicyKeepsRetryLaterButIncrementsRetryable() {
        assertEquals(QueueAction.REMOVE, RetryPolicy.actionFor("accepted"))
        assertEquals(QueueAction.REMOVE, RetryPolicy.actionFor("duplicate"))
        assertEquals(QueueAction.REMOVE, RetryPolicy.actionFor("rejected"))
        assertEquals(QueueAction.KEEP_AND_INCREMENT, RetryPolicy.actionFor("retryable"))
        assertEquals(QueueAction.KEEP, RetryPolicy.actionFor("retry_later"))
        assertEquals(QueueAction.KEEP, RetryPolicy.actionFor("in_progress"))
        assertEquals(QueueAction.KEEP_AND_INCREMENT,
            RetryPolicy.actionFor("in_progress", "job_processing_by_other_event"))
        assertEquals(QueueAction.KEEP, RetryPolicy.actionFor("orphan"))
    }

    @Test
    fun foregroundHeartbeatGateDeduplicatesWithin30Seconds() {
        val gate = ForegroundHeartbeatGate()
        assertTrue(gate.shouldSend(1_000_000L))
        assertFalse(gate.shouldSend(1_000_000L + 29_999L))
        assertTrue(gate.shouldSend(1_000_000L + 30_000L))
    }

    @Test
    fun queueCodecIgnoresBrokenJson() {
        assertTrue(QueueCodec.decode("not-json").isEmpty())
        assertTrue(QueueCodec.decode("").isEmpty())
    }
}
