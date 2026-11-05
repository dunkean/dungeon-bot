package fr.dungeonbot.protocol

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull

class PacketTest {
    private fun hex(bytes: ByteArray) = bytes.joinToString("") { "%02x".format(it) }

    /** The same two vectors are asserted against encodePacket in apps/web/src/audio.test.ts. */
    @Test
    fun matchesTheBrowserEncoder() {
        assertEquals(
            "44424f54010007000000cb04fb711f01000001020304",
            hex(encodePacket(7, 1234567890123, byteArrayOf(1, 2, 3, 4))),
        )
        assertEquals(
            "44424f540100feffffff4001000000000000ff7f",
            hex(encodePacket(4294967294, 320, byteArrayOf(-1, 127))),
        )
    }

    @Test
    fun resumedIndexCountsTimeAway() {
        assertEquals(16000 + 32000L, resumedSampleIndex(16000, 2000.0))
        assertEquals(16000L, resumedSampleIndex(16000, -500.0))
    }

    @Test
    fun rmsUsesTheFullScale() {
        assertEquals(0.0, rmsOf(ByteArray(640)))
        assertEquals(1.0, rmsOf(byteArrayOf(0, -128, 0, -128)))
    }

    @Test
    fun acceptsTableLinksAndNormalisesTheOrigin() {
        val link = assertNotNull(TableLink.parse("  https://Dungeonbot.Example.org:443/t#tok-en_1  "))
        assertEquals("https://dungeonbot.example.org", link.origin)
        assertEquals("https://dungeonbot.example.org/t#tok-en_1", link.url)
        assertEquals("https://h:8443", TableLink.parse("https://h:8443/a#x")?.origin)
        assertNotNull(TableLink.parse("https://h/j#code"))
    }

    @Test
    fun refusesAnythingElse() {
        listOf(
            "http://h/t#x",
            "https://h/t",
            "https://h/t#",
            "https://h/admin#x",
            "https://user:pw@h/t#x",
            "https://h/t?x=1#y",
            "javascript:alert(1)",
            "file:///t#x",
            "pas un lien",
            "",
        ).forEach { assertNull(TableLink.parse(it), it) }
    }

    @Test
    fun comparesOrigins() {
        assertEquals("https://h", TableLink.originOf("https://H:443/s/1?x#y"))
        assertEquals("https://h:8443", TableLink.originOf("https://h:8443/"))
        assertNull(TableLink.originOf("about:blank"))
        assertNull(TableLink.originOf(null))
    }

    @Test
    fun readsTheCsrfCookie() {
        assertEquals("a b", OkHttpTransport.csrfOf("db_session=1; db_csrf=a%20b; other=2"))
        assertNull(OkHttpTransport.csrfOf("db_session=1"))
    }

    @Test
    fun parsesTicketResponses() {
        assertEquals(
            TicketResult.Granted("abc"),
            OkHttpTransport.parseTicket(200, true, """{"ticket":"abc","expires_in":60}"""),
        )
        assertEquals(
            TicketResult.Failed(409, "Préparez"),
            OkHttpTransport.parseTicket(409, false, """{"detail":"Préparez"}"""),
        )
        assertEquals(TicketResult.Failed(502, null), OkHttpTransport.parseTicket(502, false, "<html>"))
    }
}
