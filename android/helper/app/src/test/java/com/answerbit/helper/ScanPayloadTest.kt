package com.answerbit.helper

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class ScanPayloadTest {

    @Test
    fun answerbitEnrollLink() {
        val target = ScanPayload.parse(
            "answerbit://enroll?code=abc_123&server=https%3A%2F%2Fgeo.zs-sy.com"
        )
        assertTrue(target is ScanTarget.Enroll)
        target as ScanTarget.Enroll
        assertEquals("abc_123", target.code)
        assertEquals("https://geo.zs-sy.com", target.server)
    }

    @Test
    fun helperEnrollHttpsLink() {
        val target = ScanPayload.parse(
            "https://geo.zs-sy.com/app/helper-enroll?code=bind-1"
        )
        assertTrue(target is ScanTarget.Enroll)
        target as ScanTarget.Enroll
        assertEquals("bind-1", target.code)
        assertEquals("https://geo.zs-sy.com", target.server)
    }

    @Test
    fun helperEnrollSubPathKeepsPrefix() {
        val target = ScanPayload.parse(
            "https://geo.zs-sy.com/geomonitor/app/helper-enroll?code=bind-2"
        )
        assertTrue(target is ScanTarget.Enroll)
        target as ScanTarget.Enroll
        assertEquals("https://geo.zs-sy.com/geomonitor", target.server)
    }

    @Test
    fun collectPageLink() {
        val target = ScanPayload.parse(
            "https://geo.zs-sy.com/app/collect.html?token=share-token-1"
        )
        assertTrue(target is ScanTarget.CollectLink)
        target as ScanTarget.CollectLink
        assertEquals("share-token-1", target.token)
        assertEquals("https://geo.zs-sy.com", target.server)
    }

    @Test
    fun collectPageLinkWithSubPath() {
        val target = ScanPayload.parse(
            "https://geo.zs-sy.com/geomonitor/app/collect.html?token=share-token-2"
        )
        assertTrue(target is ScanTarget.CollectLink)
        target as ScanTarget.CollectLink
        assertEquals("share-token-2", target.token)
        assertEquals("https://geo.zs-sy.com/geomonitor", target.server)
    }

    @Test
    fun bareEnrollmentCodeUsesDefaultServer() {
        val target = ScanPayload.parse(
            "abcdefghijklmnop1234", "https://geo.zs-sy.com/"
        )
        assertTrue(target is ScanTarget.Enroll)
        target as ScanTarget.Enroll
        assertEquals("abcdefghijklmnop1234", target.code)
        assertEquals("https://geo.zs-sy.com", target.server)
    }

    @Test
    fun nonAnswerBitLinkIsInvalid() {
        val target = ScanPayload.parse("https://example.com/hello")
        assertTrue(target is ScanTarget.Invalid)
    }

    @Test
    fun emptyContentIsInvalid() {
        assertTrue(ScanPayload.parse("   ") is ScanTarget.Invalid)
    }
}
