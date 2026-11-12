package com.answerbit.helper

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ShareUrlTest {

    @Test
    fun deepSeekPublicShareAccepted() {
        assertTrue(ShareUrl.isPublicShareUrl(
            "https://chat.deepseek.com/share/abc123", "deepseek"))
        assertTrue(ShareUrl.isPublicShareUrl(
            "https://WWW.DEEPSEEK.COM/share/abc123?from=app", "deepseek"))
    }

    @Test
    fun privateOrLookalikeRejected() {
        assertFalse(ShareUrl.isPublicShareUrl(
            "https://chat.deepseek.com/chat/abc123", "deepseek"))
        assertFalse(ShareUrl.isPublicShareUrl(
            "https://deepseek.com.evil.example/share/x", "deepseek"))
        assertFalse(ShareUrl.isPublicShareUrl(
            "http://chat.deepseek.com/share/x", "deepseek"))
    }

    @Test
    fun platformMismatchRejected() {
        assertFalse(ShareUrl.isPublicShareUrl(
            "https://www.qianwen.com/share/chat/abc", "deepseek"))
        assertTrue(ShareUrl.isPublicShareUrl(
            "https://www.qianwen.com/share/chat/abc", "qwen"))
    }

    @Test
    fun extractUrlsTrimsTrailingPunctuation() {
        val text = "复制成功 https://chat.deepseek.com/share/abc123。谢谢"
        assertEquals(listOf("https://chat.deepseek.com/share/abc123"),
            ShareUrl.extractHttpsUrls(text))
        assertNull(ShareUrl.firstShareUrl("没有链接", "deepseek"))
    }

    @Test
    fun baseUrlIsNotDoublePrefixed() {
        val expected = "https://geo.zs-sy.com/geomonitor/api/farm/share-events"
        assertEquals(expected, ShareUrl.apiUrl(
            "https://geo.zs-sy.com/geomonitor", "/share-events"))
        assertEquals(expected, ShareUrl.apiUrl(
            "https://geo.zs-sy.com/geomonitor/", "/share-events"))
        assertEquals(expected, ShareUrl.apiUrl(
            "https://geo.zs-sy.com/geomonitor/api/farm", "/share-events"))
        assertEquals(expected, ShareUrl.apiUrl(
            "https://geo.zs-sy.com/geomonitor/api/farm/", "/share-events"))
    }

    @Test
    fun tokenMaskNeverShowsFullValue() {
        val token = "abfh_1234567890abcdef"
        val masked = ShareUrl.maskToken(token)
        assertFalse(masked == token)
        assertTrue(masked.startsWith("abfh_1"))
        assertTrue(masked.endsWith("cdef"))
        assertEquals("****", ShareUrl.maskToken("short"))
    }
}
