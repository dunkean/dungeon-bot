package fr.dungeonbot.protocol

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertIs
import kotlin.test.assertNull

class DeepLinkTest {
    private val trusted = "https://dungeonbot.example.org"
    private val appLink = "https://dungeonbot.example.org/t#tok-en_1"
    private val otherTable = "https://dungeonbot.example.org/t#another"
    private val evil = "https://evil.example/t#tok"
    private val table = TableLink.parse(appLink)!!
    private val elsewhere = TableLink.parse("https://lan.test:8443/t#mine")!!

    /** Exactly what encodeURIComponent gives in AndroidInstall.tsx. */
    private val customLink = "dungeonbot://open?url=https%3A%2F%2Fdungeonbot.example.org%2Ft%23tok-en_1"

    private fun decide(data: String?, stored: TableLink? = null, mic: Boolean = false) =
        DeepLink.decide(data, trusted, stored, mic)

    @Test
    fun readsBothFormsOfTheSameLink() {
        assertEquals(table, DeepLink.linkOf(appLink))
        assertEquals(table, DeepLink.linkOf(customLink))
        assertEquals(table, DeepLink.linkOf(customLink.replace("dungeonbot:", "DungeonBot:")))
    }

    @Test
    fun refusesMalformedCustomLinks() {
        listOf(
            null,
            "",
            "dungeonbot://open",
            "dungeonbot://open?url=",
            "dungeonbot://open?url=pas-un-lien",
            "dungeonbot://other?url=https%3A%2F%2Fdungeonbot.example.org%2Ft%23x",
            "dungeonbot://open/path?url=https%3A%2F%2Fdungeonbot.example.org%2Ft%23x",
            "dungeonbot://open:99?url=https%3A%2F%2Fdungeonbot.example.org%2Ft%23x",
            "dungeonbot://me@open?url=https%3A%2F%2Fdungeonbot.example.org%2Ft%23x",
            "dungeonbot://open?url=https%3A%2F%2Fdungeonbot.example.org%2Ft%23x&url=https%3A%2F%2Fevil.example%2Ft%23y",
            "dungeonbot://open?x=1&url=https%3A%2F%2Fdungeonbot.example.org%2Ft%23x",
            "dungeonbot://open?url=https%3A%2F%2Fdungeonbot.example.org%2Ft#x",
            "dungeonbot://open?url=%zz",
            "dungeonbot://open?url=http%3A%2F%2Fdungeonbot.example.org%2Ft%23x",
            "dungeonbot://open?url=javascript%3Aalert(1)",
            "dungeonbot://open?url=file%3A%2F%2F%2Fdata%2Ft%23x",
            "dungeonbot://open?url=dungeonbot%3A%2F%2Fopen%3Furl%3Dx",
            "intent://open#Intent;scheme=dungeonbot;end",
        ).forEach { assertEquals(DeepLinkAction.Ignore, decide(it), "$it") }
    }

    @Test
    fun aTrustedLinkOpensWithoutAskingOnAFreshInstall() {
        assertEquals(DeepLinkAction.Open(table), decide(appLink))
        assertEquals(DeepLinkAction.Open(table), decide(customLink))
    }

    @Test
    fun anotherOriginAlwaysAsksAndShowsWhereItLeads() {
        val action = assertIs<DeepLinkAction.Confirm>(decide(evil))
        assertEquals("https://evil.example", action.link.origin)
        assertIs<DeepLinkAction.Confirm>(decide(evil, stored = table))
        assertIs<DeepLinkAction.Confirm>(
            decide("dungeonbot://open?url=https%3A%2F%2Fevil.example%2Ft%23tok", stored = table),
        )
    }

    @Test
    fun lookalikeHostsAreNotTrusted() {
        listOf(
            "https://dungeonbot.example.org.evil.example/t#x",
            "https://evildungeonbot.example.org/t#x",
            "https://dungeonbot.example.org:8443/t#x",
        ).forEach { assertIs<DeepLinkAction.Confirm>(decide(it), it) }
        assertEquals(DeepLinkAction.Ignore, decide("https://dungeonbot.example.org@evil.example/t#x"))
        assertEquals(DeepLinkAction.Ignore, decide("https://dungéonbot.example.org/t#x"))
    }

    @Test
    fun aTrustedLinkNeverSilentlyReplacesAnotherStoredOrigin() {
        assertEquals(DeepLinkAction.Confirm(table), decide(appLink, stored = elsewhere))
    }

    @Test
    fun theTableAlreadyOpenIsJustResumed() {
        assertEquals(DeepLinkAction.Resume, decide(appLink, stored = table))
        assertEquals(DeepLinkAction.Resume, decide(customLink, stored = table, mic = true))
    }

    @Test
    fun anotherTableOnTheSameSiteOpensUnlessTheMicIsLive() {
        val other = TableLink.parse(otherTable)!!
        assertEquals(DeepLinkAction.Open(other), decide(otherTable, stored = table))
        assertEquals(DeepLinkAction.Confirm(other), decide(otherTable, stored = table, mic = true))
    }

    @Test
    fun theClipboardOpensOnlyTheTrustedOrigin() {
        assertEquals(table, DeepLink.fromClipboard("  $appLink\n", trusted))
        assertNull(DeepLink.fromClipboard(evil, trusted))
        assertNull(DeepLink.fromClipboard("Voici le lien : $appLink", trusted))
        assertNull(DeepLink.fromClipboard("https://dungeonbot.example.org/autre#x", trusted))
        assertNull(DeepLink.fromClipboard(null, trusted))
    }

    @Test
    fun aPastedLinkKeepsWorkingForAnyHttpsOrigin() {
        assertEquals("https://evil.example", TableLink.parse(evil)?.origin)
        assertEquals("https://lan.test:8443", elsewhere.origin)
    }
}
