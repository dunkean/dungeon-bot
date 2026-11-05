package fr.dungeonbot.protocol

import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.long
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

class AudioStreamTest {
    private val clock = FakeClock()
    private val scheduler = ManualScheduler(clock)
    private val transport = FakeTransport()
    private val states = mutableListOf<StreamState>()
    private val stream = AudioStream("s", "d", transport, clock, scheduler, { states += it })
    private var nextFrame = 0

    private fun live() {
        stream.start()
        transport.socket.handshake()
        tick()
        transport.socket.events.onText("""{"type":"connected","mode":"demo"}""")
    }

    /** One real-time frame: 20 ms pass, then it is delivered. */
    private fun tick(count: Int = 1, deliver: Boolean = true) = repeat(count) {
        scheduler.advance(20.0)
        val current = frame(nextFrame++, clock)
        if (deliver) stream.onFrame(current)
        transport.sockets.lastOrNull()?.takeIf { it.autoAnswer }?.answerSyncs()
    }

    @Test
    fun syncEchoesTheMonotonicClockAndWaitsForReliability() {
        stream.start()
        val socket = transport.socket
        socket.events.onText("""{"type":"hello"}""")
        assertEquals(1, socket.count("sync"))
        val sent = socket.last("sync").getValue("client_send").jsonPrimitive.content.toDouble()
        assertEquals(clock.ms, sent)
        socket.serverSync(reliable = false) { clock.ms += 12 }
        assertEquals(clock.ms, socket.last("sync_result").getValue("client_recv").jsonPrimitive.content.toDouble())
        assertEquals(2, socket.count("sync"))
        tick()
        assertEquals(0, socket.packets.size, "no audio before a reliable clock")
    }

    @Test
    fun startCarriesTheCaptureTimeAndAnIntegerSampleIndex() {
        stream.start()
        val socket = transport.socket
        socket.handshake()
        tick()
        val start = socket.last("start")
        assertEquals(clock.ms - 20, start.getValue("client_time").jsonPrimitive.content.toDouble())
        val index = start.getValue("sample_index").jsonPrimitive
        assertFalse(index.content.contains('.'), "the server rejects a float sample_index")
        assertEquals(0, index.long)
        assertEquals(listOf("start", "audio"), socket.log.takeLast(2))
        assertEquals(FRAME_SAMPLES, samplesOf(socket.packets.single()))
    }

    @Test
    fun aReliableSyncSchedulesAnAlignOnTheNextFrame() {
        live()
        val socket = transport.socket
        tick(10)
        assertEquals(0, socket.count("align"))
        scheduler.advance(10_000.0)
        socket.serverSync()
        tick()
        val align = socket.last("align")
        assertEquals(frameTime(), align.getValue("client_time").jsonPrimitive.content.toDouble())
        assertEquals(
            sampleIndexOf(socket.packets.last()),
            align.getValue("sample_index").jsonPrimitive.long,
            "an align describes the frame sent right after it",
        )
        assertEquals("audio", socket.log.last())
    }

    private fun frameTime() = clock.ms - 20

    /** Any message counts as a sign of life; this one changes nothing else. */
    private fun heardFromServer() = transport.socket.events.onText("""{"type":"ack","control":"unmute"}""")

    @Test
    fun noAlignOrSyncWhileBackedUp() {
        live()
        val socket = transport.socket
        socket.autoAnswer = true
        val syncs = socket.count("sync")
        socket.queued = 100_000
        scheduler.advance(10_000.0)
        assertEquals(syncs, socket.count("sync"), "a sync behind a stall would only measure the stall")
        heardFromServer()
        socket.queued = 0
        scheduler.advance(10_000.0)
        socket.serverSync()
        socket.queued = 100_000
        tick(5)
        assertEquals(0, socket.count("align"))
        socket.queued = 0
        tick(200)
        assertEquals(1, socket.count("align"), "the align waits for the backlog to drain")
    }

    @Test
    fun noAlignWithoutRecentAcks() {
        live()
        val socket = transport.socket
        scheduler.advance(10_000.0) // The periodic sync goes out, its echo comes back late.
        heardFromServer()
        tick(60)
        socket.serverSync()
        tick()
        assertEquals(0, socket.count("align"), "60 unconfirmed packets mean the path is backed up")
        socket.events.onText("""{"type":"ack","sequence":${sequenceOf(socket.packets.last())},"queue_depth":0}""")
        tick()
        assertEquals(1, socket.count("align"))
    }

    @Test
    fun aStallHiddenInKernelBuffersCannotBurstPastTheServerLimit() {
        live()
        val socket = transport.socket
        val sent = socket.packets.size
        val syncs = socket.count("sync")
        tick(250) // 5 s where the socket accepts everything but nothing comes back.
        assertTrue(socket.packets.size - sent <= 75, "the window bounds what a release can burst")
        assertEquals(syncs + 1, socket.count("sync"), "one probe, not one per frame")
        assertTrue(stream.stats.framesBuffered > 150, "the rest waits in the ring")
    }

    @Test
    fun aSyncEchoReopensTheWindowWithoutAudioAcks() {
        live()
        transport.socket.autoAnswer = true // Like a paused session: read, but audio is never acked.
        tick(1000)
        assertEquals(0, stream.stats.framesLost)
        assertTrue(stream.stats.framesBuffered <= 1)
    }

    @Test
    fun aSlowEchoOnALiveStreamIsIgnoredWithoutClosing() {
        live()
        val socket = transport.socket
        val sync = socket.last("sync")
        clock.ms += 2500
        socket.events.onText(
            """{"type":"sync","id":"${sync.getValue("id").jsonPrimitive.content}",""" +
                """"client_send":${sync.getValue("client_send").jsonPrimitive.content},""" +
                """"server_recv":5.0,"server_send":5.0}""",
        )
        assertFalse(socket.cancelled)
        assertEquals(Phase.LIVE, stream.current.phase)
    }

    @Test
    fun aSilentSocketIsAbandonedAfterSixSecondsWithoutWaitingForItsClose() {
        live()
        val first = transport.socket
        tick(280) // 5.6 s of audio with nothing coming back
        assertEquals(1, transport.sockets.size, "still within what is allowed")
        tick(70)
        assertEquals(2, transport.sockets.size, "reconnected, though the old socket reported nothing")
        assertTrue(first.cancelled, "cancelled, not closed: a close can take minutes on a dead network")
        assertNull(first.closedWith)
    }

    @Test
    fun theReconnectAfterSilenceDoesNotWaitForTheBackoff() {
        live()
        val first = transport.socket
        while (!first.cancelled) tick()
        assertEquals(2, transport.sockets.size, "the new socket opens in the same step")
    }

    @Test
    fun whatTheSilentSocketNeverConfirmedIsSentAgain() {
        live()
        val first = transport.socket
        tick(25)
        val confirmed = sequenceOf(first.packets.last())
        first.events.onText("""{"type":"ack","sequence":$confirmed}""")
        val firstUnconfirmed = first.packets.last().let { sampleIndexOf(it) + samplesOf(it) }
        tick(350) // Stalls unnoticed: 75 packets go into the void, then the watchdog fires.
        val second = transport.socket
        assertTrue(second !== first)
        second.autoAnswer = true
        second.handshake(extraHello = ""","max_start_age_ms":20000""")
        assertEquals(firstUnconfirmed, second.last("start").getValue("sample_index").jsonPrimitive.long)
        tick(1000)
        assertEquals(0, stream.stats.framesLost, "no audio lost")
        assertEquals(0, stream.stats.framesBuffered)
        var expected = firstUnconfirmed
        second.packets.forEach {
            assertEquals(expected, sampleIndexOf(it), "contiguous from the first unconfirmed sample")
            expected += samplesOf(it)
        }
    }

    @Test
    fun lateEventsOfAnAbandonedSocketAreIgnored() {
        live()
        val first = transport.socket
        tick(350)
        val second = transport.socket
        assertTrue(second !== first)
        first.events.onClosed(4403)
        first.events.onText("""{"type":"connected","mode":"demo"}""")
        assertTrue(stream.current.running, "a refusal from the dead socket must not stop capture")
        assertEquals(2, transport.sockets.size)
    }

    @Test
    fun acksKeepTheSocket() {
        live()
        val socket = transport.socket
        repeat(120) {
            tick(25)
            socket.events.onText("""{"type":"ack","sequence":${sequenceOf(socket.packets.last())}}""")
        }
        assertEquals(1, transport.sockets.size)
    }

    @Test
    fun aMutedSocketLivesOnSyncRepliesAndGetsFifteenSeconds() {
        live()
        val socket = transport.socket
        stream.setMuted(true)
        scheduler.advance(10_000.0)
        socket.serverSync()
        scheduler.advance(10_000.0)
        socket.serverSync()
        assertEquals(1, transport.sockets.size, "a sync every 10 s is enough")
        scheduler.advance(13_000.0)
        assertEquals(1, transport.sockets.size, "13 s of silence is allowed while muted")
        scheduler.advance(3_000.0)
        assertEquals(2, transport.sockets.size, "more than 15 s is not")
    }

    @Test
    fun unmutingDoesNotTripOnTheSilenceOfTheMute() {
        live()
        val socket = transport.socket
        stream.setMuted(true)
        scheduler.advance(9_000.0)
        stream.setMuted(false)
        tick(100) // 2 s of audio right after a long quiet stretch
        assertEquals(1, transport.sockets.size)
        assertTrue(socket.packets.isNotEmpty())
    }

    @Test
    fun nothingToSendMeansTheLongerLimit() {
        live()
        scheduler.advance(14_000.0) // No frames: the recorder is restarting, for example.
        assertEquals(1, transport.sockets.size)
        scheduler.advance(2_000.0)
        assertEquals(2, transport.sockets.size)
    }

    @Test
    fun aSlowWorkerLinkIsNotMistakenForADeadSocket() {
        stream.start()
        val socket = transport.socket
        socket.handshake() // Aligned, but the server is still opening the worker link.
        tick(500)
        assertEquals(1, transport.sockets.size, "10 s without \"connected\" is not yet a lost socket")
        tick(300)
        assertEquals(2, transport.sockets.size, "the longer limit still applies")
    }

    @Test
    fun jitterSpreadsRetriesWithoutExceedingTheCap() {
        val delays = mutableListOf<Long>()
        val draws = ArrayDeque(listOf(0.0, 1.0, 0.5))
        val stream = AudioStream("s", "d", transport, clock, scheduler, {}, random = { draws.removeFirst() })
        stream.start()
        repeat(3) {
            val before = clock.ms
            val sockets = transport.sockets.size
            transport.socket.events.onClosed(1013)
            while (transport.sockets.size == sockets) scheduler.advance(1.0)
            delays += (clock.ms - before).toLong()
        }
        assertEquals(listOf(375L, 1000L, 1750L), delays)
    }

    @Test
    fun aDeviceHeldElsewhereIsRetriedForABoundedTime() {
        stream.start()
        transport.socket.handshake()
        tick()
        transport.socket.events.onText("""{"type":"connected","mode":"demo"}""")
        var closes = 0
        while (stream.current.phase != Phase.STOPPED && closes < 200) {
            transport.socket.events.onClosed(4409)
            closes++
            scheduler.advance(2_000.0)
        }
        assertEquals(Phase.STOPPED, stream.current.phase)
        assertEquals("Micro déjà actif sur une autre connexion.", stream.current.warning)
        assertTrue(closes in 40..50, "about 90 s at one try every 2 s, not forever: $closes")
    }

    @Test
    fun aHelloEndsTheWaitForADeviceHeldElsewhere() {
        stream.start()
        repeat(30) {
            transport.socket.events.onClosed(4409)
            scheduler.advance(2_000.0)
        }
        transport.socket.handshake()
        transport.socket.events.onClosed(4409)
        scheduler.advance(2_000.0)
        assertTrue(stream.current.running)
    }

    private fun pausedByServer() =
        transport.socket.events.onText("""{"type":"capture_state","state":"PAUSED"}""")

    @Test
    fun nothingIsSentDuringAPause() {
        live()
        val socket = transport.socket
        tick(10)
        pausedByServer()
        val packets = socket.packets.size
        tick(500)
        assertEquals(packets, socket.packets.size, "not one frame leaves during the pause")
        assertEquals(0, stream.stats.framesBuffered, "and none waits for later")
        assertEquals("Partie en pause", stream.current.status)
        assertTrue(stream.current.paused)
        assertEquals(1, socket.count("mute"))
    }

    @Test
    fun whatWasCapturedDuringAPauseIsNeverSentAfterIt() {
        live()
        val socket = transport.socket
        tick(10)
        pausedByServer()
        val paused = socket.packets.size
        tick(250)
        val firstAfterResume = nextFrame.toLong() * FRAME_SAMPLES
        socket.serverSync(sessionStatus = "LIVE")
        assertEquals("unmute", socket.log.last())
        tick(50)
        val after = socket.packets.drop(paused)
        assertTrue(after.isNotEmpty())
        assertEquals(firstAfterResume, sampleIndexOf(after.first()), "starts at the resume, not before")
        assertEquals(
            firstAfterResume,
            socket.last("align").getValue("sample_index").jsonPrimitive.long,
            "with a fresh anchor on that very frame",
        )
        assertEquals(Phase.LIVE, stream.current.phase)
        assertEquals("CAPTURE EN COURS", stream.current.status)
    }

    @Test
    fun buffersFromBeforeThePauseAreForgottenToo() {
        live()
        val socket = transport.socket
        socket.queued = 100_000
        tick(50)
        pausedByServer()
        assertEquals(0, stream.stats.framesBuffered)
        socket.queued = 0
        val packets = socket.packets.size
        socket.serverSync(sessionStatus = "LIVE")
        tick()
        assertEquals(packets + 1, socket.packets.size, "only the frame captured after the resume")
    }

    @Test
    fun aPauseIsAlsoLearnedFromASyncWithoutSendingAnything() {
        live()
        val socket = transport.socket
        stream.setMuted(true)
        socket.serverSync(sessionStatus = "PAUSED")
        assertEquals("Partie en pause", stream.current.status)
    }

    @Test
    fun aResumeIsNoticedWithinThreeSeconds() {
        live()
        val socket = transport.socket
        tick(2)
        pausedByServer()
        val before = socket.count("sync")
        scheduler.advance(3_000.0)
        assertEquals(before + 1, socket.count("sync"), "the sync cadence shortens at once")
        socket.serverSync(sessionStatus = "PAUSED")
        scheduler.advance(3_000.0)
        assertEquals(before + 2, socket.count("sync"))
        socket.serverSync(sessionStatus = "LIVE")
        val live = socket.count("sync")
        scheduler.advance(9_000.0)
        assertEquals(live, socket.count("sync"), "back to every 10 s after the resume")
    }

    @Test
    fun theWatchdogTreatsAPauseAsMuted() {
        live()
        val socket = transport.socket
        pausedByServer()
        tick(500) // 10 s of frames discarded on the phone, with no answer yet
        assertEquals(1, transport.sockets.size, "not the 6 s limit of a socket that sends")
        tick(300)
        assertEquals(2, transport.sockets.size, "the 15 s limit still applies")
        assertTrue(socket.cancelled)
    }

    @Test
    fun aSocketReplacedDuringAPauseStaysQuiet() {
        live()
        tick(10)
        pausedByServer()
        transport.socket.events.onFailure(null)
        tick(100)
        val next = transport.socket
        next.handshake(sessionStatus = "PAUSED")
        tick(100)
        assertEquals("mute", next.log.last { it == "mute" || it == "start" || it == "audio" })
        assertEquals(0, next.packets.size)
        assertEquals(0, next.count("start"))
        next.serverSync(sessionStatus = "LIVE")
        tick()
        assertEquals(1, next.count("start"), "the first anchor of this socket comes with the resume")
    }

    @Test
    fun aReconnectStartedBeforeThePauseDoesNotReplayIntoIt() {
        live()
        tick(10)
        transport.socket.events.onFailure(null)
        tick(100)
        val next = transport.socket
        next.handshake(extraHello = ""","max_start_age_ms":20000""", sessionStatus = "PAUSED")
        assertEquals(0, next.packets.size, "the status comes with the sync, before any audio")
        assertEquals(0, stream.stats.framesBuffered)
    }

    @Test
    fun theUsersOwnMuteSurvivesTheResume() {
        live()
        val socket = transport.socket
        stream.setMuted(true)
        pausedByServer()
        socket.serverSync(sessionStatus = "LIVE")
        assertEquals(0, socket.count("unmute"))
        assertEquals("Mon enregistrement en pause", stream.current.status)
        tick(10)
        assertFalse(stream.current.paused)
    }

    @Test
    fun unmutingDuringAPauseSendsNothing() {
        live()
        val socket = transport.socket
        stream.setMuted(true)
        pausedByServer()
        val packets = socket.packets.size
        stream.setMuted(false)
        tick(50)
        assertEquals(0, socket.count("unmute"))
        assertEquals(packets, socket.packets.size)
    }

    @Test
    fun anOlderServerWithoutAStatusBehavesAsBefore() {
        live()
        val socket = transport.socket
        scheduler.advance(10_000.0)
        socket.serverSync(sessionStatus = null)
        tick()
        assertFalse(stream.current.paused)
        assertEquals("CAPTURE EN COURS", stream.current.status)
        assertEquals("audio", socket.log.last())
    }

    @Test
    fun theEndOfTheSessionStopsAPausedStream() {
        listOf("ENDED", "STOPPING").forEach { status ->
            val transport = FakeTransport()
            val stream = AudioStream("s", "d", transport, clock, scheduler, {})
            stream.start()
            transport.socket.handshake()
            transport.socket.events.onText("""{"type":"capture_state","state":"PAUSED"}""")
            transport.socket.serverSync(sessionStatus = status)
            assertEquals(Phase.STOPPED, stream.current.phase, status)
            assertEquals("La partie est terminée.", stream.current.warning)
            assertEquals(1000, transport.socket.closedWith, "a paused mic must not stay open forever")
        }
    }

    @Test
    fun aSlowSyncIsNeverReported() {
        stream.start()
        val socket = transport.socket
        socket.events.onText("""{"type":"hello"}""")
        val sync = socket.last("sync")
        clock.ms += 2500
        socket.events.onText(
            """{"type":"sync","id":"${sync.getValue("id").jsonPrimitive.content}",""" +
                """"client_send":${sync.getValue("client_send").jsonPrimitive.content},""" +
                """"server_recv":5.0,"server_send":5.0}""",
        )
        assertEquals(0, socket.count("sync_result"), "above 2 s the server would close the stream")
        assertEquals(2, socket.count("sync"), "a fresh sample replaces it")
    }

    @Test
    fun aShortStallIsBufferedThenSentContiguously() {
        live()
        val socket = transport.socket
        socket.autoAnswer = true
        tick(5)
        val before = socket.packets.size
        socket.queued = 100_000
        tick(250) // 5 s of stall, under what the watchdog allows
        assertEquals(before, socket.packets.size)
        assertEquals(250, stream.stats.framesBuffered)
        assertEquals(1, transport.sockets.size)
        socket.queued = 0
        tick(1000)
        assertEquals(0, stream.stats.framesBuffered, "the backlog drains while capture continues")
        assertEquals(0, stream.stats.framesLost)
        var expected = sampleIndexOf(socket.packets.first())
        socket.packets.forEach {
            assertEquals(expected, sampleIndexOf(it))
            expected += samplesOf(it)
        }
    }

    @Test
    fun catchUpStaysUnderTheServerRate() {
        live()
        val socket = transport.socket
        socket.autoAnswer = true
        socket.queued = 100_000
        tick(250)
        socket.queued = 0
        val before = socket.packets.size
        tick(250) // 5 s
        val sent = socket.packets.size - before
        assertTrue(sent <= 25 + 5 * 55 + 1, "$sent packets in 5 s exceeds the pacing")
        assertTrue(socket.packets.takeLast(sent).all { samplesOf(it) in 320..640 })
        assertTrue(socket.packets.takeLast(sent).any { samplesOf(it) == 640 })
    }

    @Test
    fun beyondTheRingTheOldestAudioIsLostAndCounted() {
        live()
        transport.nextTicket = { TicketResult.Failed(null, null) }
        transport.socket.events.onFailure(null)
        tick(1024 + 100)
        assertEquals(1024, stream.stats.framesBuffered)
        assertEquals(101, stream.stats.framesLost, "the 100 extra, and the frame never confirmed")
    }

    @Test
    fun aNewSocketGetsAFreshTicketAndKeepsTheSampleIndex() {
        live()
        tick(50)
        val first = transport.socket
        val lastIndex = sampleIndexOf(first.packets.last())
        val lastSequence = sequenceOf(first.packets.last())
        first.events.onClosed(1013)
        assertEquals(Phase.WAITING, stream.current.phase)
        tick(25) // 500 ms backoff
        assertEquals(2, transport.sockets.size)
        assertEquals(2, transport.tickets.toSet().size, "tickets are single use")
        val second = transport.socket
        second.handshake()
        tick()
        val start = second.last("start").getValue("sample_index").jsonPrimitive.long
        assertTrue(start > 0, "the sample index must not restart")
        assertTrue(sampleIndexOf(second.packets.last()) > lastIndex - 16000)
        assertEquals((lastSequence + 1), sequenceOf(second.packets.first()))
    }

    @Test
    fun aNewSocketReplaysOnlyWhatTheServerCanStillAnchor() {
        live()
        tick(50)
        val first = transport.socket
        first.events.onText("""{"type":"ack","sequence":${sequenceOf(first.packets.last())}}""")
        first.events.onFailure(null)
        tick(150) // 3 s offline
        val second = transport.socket
        second.handshake()
        val start = second.last("start")
        val age = clock.ms - start.getValue("client_time").jsonPrimitive.content.toDouble()
        assertTrue(age <= 1000.0, "anchor is $age ms old, the server allows 2000 at most")
        assertTrue(age > 900.0, "the recent audio is kept, not dropped")
        assertEquals(start.getValue("sample_index").jsonPrimitive.long, sampleIndexOf(second.packets.first()))
    }

    @Test
    fun aServerAcceptingOlderAnchorsGetsTheWholeBacklog() {
        live()
        tick(50)
        val first = transport.socket
        first.events.onText("""{"type":"ack","sequence":${sequenceOf(first.packets.last())}}""")
        val resume = nextFrame
        first.events.onFailure(null)
        tick(300) // 6 s offline
        val second = transport.socket
        second.autoAnswer = true
        second.handshake(extraHello = ""","max_start_age_ms":20000""")
        tick()
        assertEquals(resume.toLong() * FRAME_SAMPLES, second.last("start").getValue("sample_index").jsonPrimitive.long)
        tick(1000)
        assertEquals(0, stream.stats.framesLost)
    }

    @Test
    fun theFinalCloseCodesStopForGood() {
        listOf(4400, 4401, 4403).forEach { code ->
            val transport = FakeTransport()
            val stream = AudioStream("s", "d", transport, clock, scheduler, {})
            stream.start()
            transport.socket.handshake()
            transport.socket.events.onClosed(code)
            assertEquals(Phase.STOPPED, stream.current.phase, "$code")
            scheduler.advance(60_000.0)
            assertEquals(1, transport.sockets.size, "$code")
        }
    }

    @Test
    fun transientCloseCodesReconnect() {
        listOf(1013, 1006, 1012, 4409).forEach { code ->
            val transport = FakeTransport()
            val stream = AudioStream("s", "d", transport, clock, scheduler, {})
            stream.start()
            transport.socket.handshake()
            transport.socket.events.onClosed(code)
            assertEquals(Phase.WAITING, stream.current.phase, "$code")
            scheduler.advance(5_000.0)
            assertEquals(2, transport.sockets.size, "$code")
            stream.stop()
        }
    }

    @Test
    fun aRefusedHandshakeRetriesLongEnoughForTheServerToForgetADeadSocket() {
        stream.start()
        var attempts = 0
        while (stream.current.phase != Phase.STOPPED && attempts < 100) {
            transport.socket.events.onFailure(403)
            attempts++
            scheduler.advance(2_000.0)
        }
        assertEquals(ReconnectPolicy.MAX_REFUSED_HANDSHAKES, attempts)
    }

    @Test
    fun backoffIsBoundedAndResetsOnceConnected() {
        assertEquals(listOf(500L, 1000L, 2000L, 2000L, 2000L), (0..4).map { ReconnectPolicy.delayMs(it) })
        assertEquals(2000L, ReconnectPolicy.delayMs(1000))
        assertEquals(1500L, ReconnectPolicy.delayMs(1000, random = 0.0), "jitter never exceeds the cap")
        stream.start()
        repeat(4) {
            transport.socket.events.onFailure(null)
            scheduler.advance(5_000.0)
        }
        transport.socket.handshake()
        tick()
        transport.socket.events.onText("""{"type":"connected","mode":"demo"}""")
        val sockets = transport.sockets.size
        transport.socket.events.onClosed(1013)
        scheduler.advance(500.0)
        assertEquals(sockets + 1, transport.sockets.size)
    }

    @Test
    fun ticketFailuresFollowTheBrowser() {
        listOf(401, 403, 404, 409).forEach { status ->
            val transport = FakeTransport()
            transport.nextTicket = { TicketResult.Failed(status, "Non") }
            val stream = AudioStream("s", "d", transport, clock, scheduler, {})
            stream.start()
            assertEquals(Phase.STOPPED, stream.current.phase, "$status")
            assertEquals("Non", stream.current.warning)
        }
        listOf(null, 429, 502).forEach { status ->
            val transport = FakeTransport()
            var calls = 0
            transport.nextTicket = {
                calls++
                TicketResult.Failed(status, null)
            }
            val stream = AudioStream("s", "d", transport, clock, scheduler, {})
            stream.start()
            assertEquals(Phase.WAITING, stream.current.phase, "$status")
            scheduler.advance(2_000.0)
            assertTrue(calls >= 2, "the ticket retry uses the 2 s cap too, not 5 s ($status)")
            stream.stop()
        }
    }

    @Test
    fun theNetworkComingBackSkipsTheBackoff() {
        stream.start()
        transport.socket.events.onFailure(null)
        assertEquals(1, transport.sockets.size)
        stream.networkAvailable()
        assertEquals(2, transport.sockets.size, "no wait for the backoff")
    }

    @Test
    fun aNetworkChangeDropsTheSocketAndReconnects() {
        live()
        val first = transport.socket
        stream.networkChanged()
        assertTrue(first.cancelled)
        stream.networkAvailable()
        assertEquals(2, transport.sockets.size)
    }

    @Test
    fun muteForgetsBufferedAudioAndUnmuteRealigns() {
        live()
        val socket = transport.socket
        socket.queued = 100_000
        tick(10)
        stream.setMuted(true)
        assertEquals("mute", socket.log.last())
        assertEquals(0, stream.stats.framesBuffered, "nothing from before the mute may leave later")
        socket.queued = 0
        val packets = socket.packets.size
        tick(50)
        assertEquals(packets, socket.packets.size)
        assertEquals("Mon enregistrement en pause", stream.current.status)
        stream.setMuted(false)
        assertEquals("unmute", socket.log.last())
        tick()
        assertEquals(listOf("unmute", "align", "audio"), socket.log.takeLast(3))
    }

    @Test
    fun aMutedStreamSaysSoAfterAReconnect() {
        stream.start(muted = true)
        val socket = transport.socket
        socket.handshake()
        assertEquals("mute", socket.log.last())
        tick(10)
        assertEquals(0, socket.packets.size)
    }

    @Test
    fun heldAndMutedAreIndependent() {
        live()
        val socket = transport.socket
        stream.setHeld(true)
        assertEquals("mute", socket.log.last())
        stream.setMuted(true)
        stream.setHeld(false)
        assertEquals(1, socket.count("mute"))
        assertEquals(0, socket.count("unmute"), "the user's mute survives the end of a web capture")
        stream.setMuted(false)
        assertEquals(1, socket.count("unmute"))
    }

    @Test
    fun acksReleaseFramesFromTheRing() {
        live()
        val socket = transport.socket
        tick(30)
        assertEquals(0, stream.stats.framesBuffered)
        socket.events.onText("""{"type":"ack","sequence":${sequenceOf(socket.packets[24])}}""")
        socket.events.onFailure(null)
        tick(25)
        val next = transport.socket
        next.handshake()
        tick()
        val start = next.last("start").getValue("sample_index").jsonPrimitive.long
        assertEquals(sampleIndexOf(socket.packets[25]), start, "only unacknowledged audio is sent again")
    }

    @Test
    fun theSequenceWrapsAt32Bits() {
        val ring = CaptureRing(8)
        repeat(3) { ring.add(frame(it, clock)) }
        ring.markSent(1, 0xFFFFFFFFL)
        ring.markSent(1, 0L)
        ring.markSent(1, 1L)
        ring.ack(0L)
        assertEquals(1, ring.size)
    }

    @Test
    fun stopSaysGoodbyeAndForgetsEverything() {
        live()
        val socket = transport.socket
        socket.queued = 100_000
        tick(10)
        stream.stop()
        assertEquals("close", socket.log.last())
        assertEquals(1000, socket.closedWith)
        assertEquals(0, stream.stats.framesBuffered)
        assertEquals(Phase.STOPPED, stream.current.phase)
        assertNull(stream.current.warning)
        scheduler.advance(60_000.0)
        assertEquals(1, transport.sockets.size)
    }

    @Test
    fun repeatedCleanClosesMeanTheSessionEnded() {
        stream.start()
        repeat(ReconnectPolicy.MAX_CLEAN_CLOSES) {
            transport.socket.events.onClosed(1000)
            scheduler.advance(5_000.0)
        }
        assertEquals(Phase.STOPPED, stream.current.phase)
    }

    @Test
    fun rateMeterComparesSamplesWithWallTime() {
        val meter = RateMeter(0.0)
        meter.add(16000)
        assertEquals(1.0, meter.windowRatio(1000.0), 1e-9)
        meter.add(15120)
        assertEquals(0.945, meter.windowRatio(2000.0), 1e-9)
        assertEquals(0.9725, meter.totalRatio(2000.0), 1e-9)
    }
}
