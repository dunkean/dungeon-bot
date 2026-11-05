package fr.dungeonbot.protocol

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.nio.ByteBuffer
import java.nio.ByteOrder

class FakeClock(var ms: Double = 1000.0) : MonotonicClock {
    override fun nowMs() = ms
}

/** Runs posted tasks at once and timers when the test advances the clock. */
class ManualScheduler(private val clock: FakeClock) : Scheduler {
    private class Timer(val at: Double, val task: () -> Unit, var cancelled: Boolean = false)

    private val timers = mutableListOf<Timer>()

    override fun post(task: () -> Unit) = task()

    override fun schedule(delayMs: Long, task: () -> Unit): Cancellable {
        val timer = Timer(clock.ms + delayMs, task)
        timers += timer
        return Cancellable { timer.cancelled = true }
    }

    fun advance(ms: Double) {
        val end = clock.ms + ms
        while (true) {
            val next = timers.filter { !it.cancelled && it.at <= end }.minByOrNull { it.at } ?: break
            timers -= next
            clock.ms = next.at
            next.task()
        }
        clock.ms = end
    }
}

class FakeSocket(val events: SocketEvents) : StreamSocket {
    val texts = mutableListOf<JsonObject>()
    val packets = mutableListOf<ByteArray>()
    /** Everything sent in order, as "type" or "audio". */
    val log = mutableListOf<String>()
    var queued = 0L
    var cancelled = false

    /** Answers pending syncs at the end of each tick, like a server keeping up. */
    var autoAnswer = false
    private var answered = 0
    var closedWith: Int? = null

    override fun sendText(text: String) {
        val json = Json.parseToJsonElement(text).jsonObject
        texts += json
        log += json.getValue("type").jsonPrimitive.content
    }

    override fun sendBinary(bytes: ByteArray) {
        packets += bytes
        log += "audio"
    }

    override fun queuedBytes() = queued

    override fun close(code: Int) {
        closedWith = code
    }

    /** Reports nothing, like a socket on a dead network: the client must not wait for it. */
    override fun cancel() {
        cancelled = true
    }

    fun answerSyncs() {
        val syncs = texts.filter { it.getValue("type").jsonPrimitive.content == "sync" }
        syncs.drop(answered).forEach { sync ->
            val id = sync.getValue("id").jsonPrimitive.content
            val sent = sync.getValue("client_send").jsonPrimitive.content
            events.onText(
                """{"type":"sync","id":"$id","client_send":$sent,"server_recv":5.0,"server_send":5.0}""",
            )
        }
        answered = syncs.size
    }

    fun last(type: String) = texts.last { it.getValue("type").jsonPrimitive.content == type }
    fun count(type: String) = log.count { it == type }
}

class FakeTransport : Transport {
    val sockets = mutableListOf<FakeSocket>()
    val tickets = mutableListOf<String>()
    var nextTicket: () -> TicketResult = { TicketResult.Granted("ticket-${tickets.size}") }

    override fun fetchTicket(sessionId: String, deviceId: String, done: (TicketResult) -> Unit) {
        val result = nextTicket()
        if (result is TicketResult.Granted) tickets += result.ticket
        done(result)
    }

    override fun open(sessionId: String, ticket: String, events: SocketEvents): StreamSocket =
        FakeSocket(events).also { sockets += it }

    val socket: FakeSocket get() = sockets.last()
}

/** Plays the server side of the sync exchange until the stream is aligned. */
fun FakeSocket.handshake(
    extraHello: String = "",
    sessionStatus: String? = null,
    answer: (FakeSocket) -> Unit = {},
) {
    events.onText("""{"type":"hello","protocol_version":1$extraHello}""")
    repeat(3) { index -> serverSync(reliable = index == 2, sessionStatus = sessionStatus) }
    answer(this)
}

fun FakeSocket.serverSync(
    reliable: Boolean = true,
    sessionStatus: String? = null,
    delayed: () -> Unit = {},
) {
    val sync = last("sync")
    val id = sync.getValue("id").jsonPrimitive.content
    val sent = sync.getValue("client_send").jsonPrimitive.content
    delayed()
    events.onText(
        """{"type":"sync","id":"$id","client_send":$sent,"server_recv":5.0,"server_send":5.0}""",
    )
    val status = sessionStatus?.let { ""","session_status":"$it"""" }.orEmpty()
    events.onText("""{"type":"sync_ack","reliable":$reliable,"uncertainty_ms":1.0$status}""")
}

fun frame(index: Int, clock: FakeClock, bytes: Byte = 0): Frame =
    Frame(ByteArray(FRAME_SAMPLES * 2) { bytes }, index.toLong() * FRAME_SAMPLES, clock.ms - 20)

fun sampleIndexOf(packet: ByteArray): Long =
    ByteBuffer.wrap(packet).order(ByteOrder.LITTLE_ENDIAN).getLong(10)

fun sequenceOf(packet: ByteArray): Long =
    ByteBuffer.wrap(packet).order(ByteOrder.LITTLE_ENDIAN).getInt(6).toLong() and 0xFFFFFFFFL

fun samplesOf(packet: ByteArray): Int = (packet.size - HEADER_BYTES) / 2
