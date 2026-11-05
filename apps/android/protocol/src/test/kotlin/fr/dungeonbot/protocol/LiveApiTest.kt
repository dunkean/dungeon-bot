package fr.dungeonbot.protocol

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.int
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.long
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.junit.Assume.assumeTrue
import java.io.File
import java.net.ServerSocket
import java.net.Socket
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue

/** A TCP relay that can stall traffic, cut it, or leave the server holding a dead socket. */
private class FaultyProxy(listenPort: Int, private val upstreamPort: Int) {
    private val server = ServerSocket(listenPort)
    private class Link(val client: Socket, val upstream: Socket) {
        @Volatile var frozen = false
    }

    private val links = CopyOnWriteArrayList<Link>()

    @Volatile var stalled = false

    @Volatile var refusing = false

    /** Relays stop passing anything on, even a close, so the server keeps believing in the socket. */
    @Volatile var deaf = false

    init {
        thread(isDaemon = true) {
            while (!server.isClosed) {
                val client = try {
                    server.accept()
                } catch (_: Exception) {
                    break
                }
                if (refusing) {
                    client.close()
                    continue
                }
                val upstream = Socket("localhost", upstreamPort)
                val link = Link(client, upstream)
                links += link
                relay(link, client, upstream)
                relay(link, upstream, client)
            }
        }
    }

    private fun relay(link: Link, from: Socket, to: Socket) = thread(isDaemon = true) {
        val buffer = ByteArray(8192)
        try {
            while (true) {
                val count = from.getInputStream().read(buffer)
                if (count < 0) break
                while (stalled || link.frozen) Thread.sleep(5)
                if (deaf) continue
                to.getOutputStream().write(buffer, 0, count)
            }
        } catch (_: Exception) {
            // One side went away.
        }
        if (!deaf) runCatching { to.shutdownOutput() }
    }

    fun cut() {
        links.forEach {
            runCatching { it.client.close() }
            runCatching { it.upstream.close() }
        }
        links.clear()
    }

    /**
     * Current sockets stop moving in both directions and nobody is told: no FIN, no RST, like a
     * network that dies under an open connection. New connections go through normally.
     */
    fun freezeCurrentSockets() {
        links.forEach { it.frozen = true }
        links.clear()
    }

    /** The phone's network died: the phone knows, the server does not. New connections work. */
    fun cutClientOnly() {
        val dead = links.toList()
        links.clear()
        deaf = true
        dead.forEach { runCatching { it.client.close() } }
        Thread.sleep(200) // Let the relays see the close while deaf, then serve new sockets again.
        deaf = false
    }

    fun close() = server.close()
}

/**
 * The shipped protocol code against the real API over real sockets, with faults. Needs the harness
 * described in apps/android/README.md, and runs only with -PliveApi=<path to live.json>.
 */
class LiveApiTest {
    private val executor = Executors.newSingleThreadScheduledExecutor()
    private val scheduler = object : Scheduler {
        override fun post(task: () -> Unit) {
            executor.execute(task)
        }

        override fun schedule(delayMs: Long, task: () -> Unit): Cancellable {
            val future = executor.schedule(task, delayMs, TimeUnit.MILLISECONDS)
            return Cancellable { future.cancel(false) }
        }
    }
    private val clock = MonotonicClock { System.nanoTime() / 1e6 }
    private val states = CopyOnWriteArrayList<StreamState>()

    private fun <T> onThread(task: () -> T): T = executor.submit<T> { task() }.get()

    private fun report(label: String, stream: AudioStream) {
        val stats = onThread { stream.stats }
        val state = onThread { stream.current }
        println("[live] $label: ${state.phase} \"${state.status}\" $stats")
    }

    private fun waitFor(what: String, seconds: Int, condition: () -> Boolean) {
        val end = System.nanoTime() + seconds * 1_000_000_000L
        while (!condition()) {
            assertTrue(System.nanoTime() < end, "timed out waiting for $what")
            Thread.sleep(50)
        }
    }

    /** Records what the client really observes, to check claims about the server's behaviour. */
    private class Spy(private val inner: Transport) : Transport by inner {
        val closes = CopyOnWriteArrayList<Int>()

        override fun open(sessionId: String, ticket: String, events: SocketEvents): StreamSocket =
            inner.open(
                sessionId,
                ticket,
                object : SocketEvents by events {
                    override fun onClosed(code: Int) {
                        closes += code
                        events.onClosed(code)
                    }

                    override fun onFailure(httpStatus: Int?) {
                        httpStatus?.let { closes += it }
                        events.onFailure(httpStatus)
                    }
                },
            )
    }

    /** Sample ranges the worker never received between the first and the last packet. */
    private fun holes(statsFile: File): List<Pair<Long, Long>> {
        val stats = Json.parseToJsonElement(statsFile.readText()).jsonObject
        val ranges = stats.getValue("packets").jsonArray.map {
            val pair = it.jsonArray
            pair[0].jsonPrimitive.long to pair[0].jsonPrimitive.long + pair[1].jsonPrimitive.int
        }.sortedBy { it.first }
        val found = mutableListOf<Pair<Long, Long>>()
        var end = ranges.first().second
        ranges.drop(1).forEach { (start, stop) ->
            if (start > end) found += end to start
            end = maxOf(end, stop)
        }
        return found
    }

    @Test
    fun survivesStallsAndNetworkLossWithoutLosingAudio() {
        val path = System.getProperty("dungeonbot.liveApi")
        assumeTrue("needs -PliveApi", path != null)
        val config = Json.parseToJsonElement(File(path).readText()).jsonObject
        val text = { key: String -> config.getValue(key).jsonPrimitive.content }
        val statsFile = File(File(path).parentFile, "stats.json")
        val proxy = FaultyProxy(text("proxyPort").toInt(), text("upstreamPort").toInt())
        val transport = Spy(OkHttpTransport(text("origin"), { text("cookie") }))
        val stream = AudioStream(text("session"), text("device"), transport, clock, scheduler, {
            states += it
            println("[live] state ${it.phase} \"${it.status}\" warning=${it.warning}")
        })
        val feeding = java.util.concurrent.atomic.AtomicBoolean(true)
        val meter = RateMeter(clock.nowMs())
        val captureSample = java.util.concurrent.atomic.AtomicLong()
        val http = OkHttpClient()
        val session = { action: String ->
            val cookie = text("cookie")
            val request = Request.Builder()
                .url("${text("origin")}/api/v1/sessions/${text("session")}/$action")
                .post(ByteArray(0).toRequestBody())
                .header("Origin", text("origin"))
                .header("Cookie", cookie)
                .header("X-CSRF-Token", OkHttpTransport.csrfOf(cookie)!!)
                .build()
            http.newCall(request).execute().use { assertTrue(it.isSuccessful, "$action: ${it.code}") }
        }
        val feeder = thread(isDaemon = true) {
            val started = System.nanoTime()
            var index = 0L
            while (feeding.get()) {
                val due = started + index * 20_000_000L
                val wait = due - System.nanoTime()
                if (wait > 0) Thread.sleep(wait / 1_000_000, (wait % 1_000_000).toInt())
                val pcm = ByteArray(FRAME_SAMPLES * 2) { (it * 7).toByte() }
                val captured = clock.nowMs() - 20
                val frame = Frame(pcm, index * FRAME_SAMPLES, captured)
                meter.add(FRAME_SAMPLES)
                captureSample.set(frame.endSample)
                scheduler.post { stream.onFrame(frame) }
                index++
            }
        }
        val live = { onThread { stream.current.status } == "CAPTURE EN COURS" }
        try {
            scheduler.post { stream.start() }
            waitFor("the stream to go live", 20, live)
            assertEquals("demo", onThread { stream.current.mode })
            Thread.sleep(32_000) // Three periodic syncs, each followed by an align.
            report("after 32 s live", stream)
            Thread.sleep(1_500) // The harness reports once a second.
            val steady = Json.parseToJsonElement(statsFile.readText()).jsonObject
            val steadyAligns = steady.getValue("alignments").jsonPrimitive.int
            println("[live] aligns at the worker in steady state: $steadyAligns")
            assertEquals(3, steadyAligns, "the drift probe goes out every 10 s")

            println("[live] --- 4 s stall, under the watchdog: the socket must survive it")
            proxy.stalled = true
            Thread.sleep(4_000)
            report("during stall", stream)
            proxy.stalled = false
            waitFor("the backlog to drain", 25) { onThread { stream.stats.framesBuffered } <= 2 }
            report("backlog drained", stream)
            assertEquals(0L, onThread { stream.stats.reconnects }, "a short stall must not cost the socket")

            println("[live] --- silent stall: the socket freezes, nothing closes")
            val lostBefore = onThread { stream.stats.framesLost }
            val reconnectsBefore = onThread { stream.stats.reconnects }
            val frozenAt = System.nanoTime()
            val msSince = { (System.nanoTime() - frozenAt) / 1_000_000 }
            proxy.freezeCurrentSockets()
            waitFor("the watchdog to notice", 10) { onThread { stream.stats.reconnects } > reconnectsBefore }
            val noticed = msSince()
            waitFor("the stream to come back", 25, live)
            val confirmed = msSince()
            waitFor("the replay to finish", 25) { onThread { stream.stats.framesBuffered } <= 2 }
            val drained = msSince()
            val lostInStall = onThread { stream.stats.framesLost } - lostBefore
            println("[live] silent stall: noticed after $noticed ms, stream confirmed after $confirmed ms, " +
                "backlog replayed after $drained ms, frames lost $lostInStall (${lostInStall * 20} ms)")
            println("[live] close codes so far: ${transport.closes.groupBy { it }.mapValues { it.value.size }}")
            assertTrue(noticed in 5_000..8_000, "the watchdog fires at about 6 s: $noticed ms")
            assertEquals(0L, lostInStall, "the ring replays what the frozen socket never confirmed")

            println("[live] --- network down for 6 s")
            proxy.refusing = true
            proxy.cut()
            Thread.sleep(6_000)
            report("network down", stream)
            proxy.refusing = false
            onThread { stream.networkAvailable() }
            waitFor("the stream to come back", 25, live)
            waitFor("the replay to finish", 25) { onThread { stream.stats.framesBuffered } <= 2 }
            report("after reconnect", stream)

            println("[live] --- socket left open on the server")
            proxy.cutClientOnly()
            val held = System.nanoTime()
            waitFor("the client to notice", 5) { onThread { stream.current.status } != "CAPTURE EN COURS" }
            waitFor("the server to release the dead socket", 75, live)
            println("[live] back after ${(System.nanoTime() - held) / 1_000_000} ms")
            println("[live] close codes: ${transport.closes.groupBy { it }.mapValues { it.value.size }}")
            assertTrue(4409 in transport.closes, "this scenario must exercise a refused takeover")
            waitFor("the replay to finish", 25) { onThread { stream.stats.framesBuffered } <= 2 }
            Thread.sleep(3_000)
            report("after dead socket", stream)
            println("[live] --- session pause and resume")
            val sentBeforePause = onThread { stream.stats.framesSent }
            session("pause")
            val pausedAt = System.nanoTime()
            waitFor("the phone to stop", 6) { onThread { stream.current.paused } }
            val noticedPause = (System.nanoTime() - pausedAt) / 1_000_000
            val sentAtNotice = onThread { stream.stats.framesSent }
            val pauseStart = captureSample.get()
            Thread.sleep(8_000) // Long enough for a few of the paused syncs.
            report("during pause", stream)
            val sentDuringPause = onThread { stream.stats.framesSent } - sentAtNotice
            assertEquals("Partie en pause", onThread { stream.current.status })
            assertEquals(0, onThread { stream.stats.framesBuffered }, "nothing is kept for later")
            session("resume")
            val resumedAt = System.nanoTime()
            val pauseEnd = captureSample.get()
            waitFor("audio to flow again", 8) { onThread { stream.stats.framesSent } > sentAtNotice }
            val resumeDelay = (System.nanoTime() - resumedAt) / 1_000_000
            Thread.sleep(3_000)
            report("after resume", stream)
            println("[live] pause: noticed after $noticedPause ms, ${sentAtNotice - sentBeforePause} frames " +
                "were already on their way, frames sent during the pause $sentDuringPause, " +
                "resume delay $resumeDelay ms")
            assertEquals(0L, sentDuringPause, "nothing may leave the phone during a pause")
            assertTrue(resumeDelay <= 4_000, "a resume is noticed within about 3 s: $resumeDelay ms")
            println("[live] rate ratio %.4f".format(meter.totalRatio(clock.nowMs())))

            Thread.sleep(2_500) // Let the harness write its last report.
            val found = holes(statsFile)
            val stats = Json.parseToJsonElement(statsFile.readText()).jsonObject
            println("[live] worker packets=${stats.getValue("packets").jsonArray.size} " +
                "hellos=${stats["hellos"]} alignments=${stats["alignments"]} bad=${stats["bad"]}")
            println("[live] holes=${found.map { (a, b) -> "${(b - a) / 16} ms at ${a / 16000.0} s" }}")
            assertEquals(0, stats.getValue("bad").jsonPrimitive.int, "the server decodes every packet")
            assertTrue(stats.getValue("alignments").jsonPrimitive.int >= 1, "aligns reach the worker")
            val packets = stats.getValue("packets").jsonArray.map { it.jsonArray[0].jsonPrimitive.long }
            assertTrue(
                packets.none { it in pauseStart until pauseEnd },
                "the worker received audio captured during the pause",
            )
            val unexplained = found.filter { (start, stop) -> stop <= pauseStart || start >= pauseEnd }
            assertTrue(unexplained.isEmpty(), "no fault here outlasts the ring: $found")
            assertEquals(1, found.size, "the only hole is the pause itself: $found")
        } finally {
            feeding.set(false)
            feeder.join(1000)
            onThread { stream.stop() }
            report("stopped", stream)
            Thread.sleep(500)
            proxy.close()
            executor.shutdown()
        }
    }
}
