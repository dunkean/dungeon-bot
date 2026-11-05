package fr.dungeonbot.protocol

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.longOrNull
import kotlinx.serialization.json.put
import java.util.UUID
import kotlin.random.Random

/**
 * Milliseconds on a clock that never jumps, like `performance.now()` in the browser. It must not be
 * the wall clock: the server maps it to its own time from the sync exchange and only corrects the
 * offset by 2 ms per sample, so a jump would push every anchor out of its 2 s window.
 */
fun interface MonotonicClock {
    fun nowMs(): Double
}

fun interface Cancellable {
    fun cancel()
}

/** Runs everything on one thread; AudioStream relies on it instead of locks. */
interface Scheduler {
    fun post(task: () -> Unit)
    fun schedule(delayMs: Long, task: () -> Unit): Cancellable
}

interface StreamSocket {
    fun sendText(text: String)
    fun sendBinary(bytes: ByteArray)
    fun queuedBytes(): Long
    fun close(code: Int)
    fun cancel()
}

interface SocketEvents {
    fun onText(text: String)
    fun onClosed(code: Int)

    /** [httpStatus] is set when the handshake was refused, null when the network failed. */
    fun onFailure(httpStatus: Int?)
}

sealed interface TicketResult {
    data class Granted(val ticket: String) : TicketResult
    data class Failed(val status: Int?, val detail: String?) : TicketResult
}

interface Transport {
    fun fetchTicket(sessionId: String, deviceId: String, done: (TicketResult) -> Unit)
    fun open(sessionId: String, ticket: String, events: SocketEvents): StreamSocket
}

data class StreamConfig(
    /** 20.48 s of 20 ms frames, about 700 KB. */
    val ringFrames: Int = 1024,
    /**
     * How far back a new socket may start. The server rejects a `start` older than 2 s and a socket
     * running more than 2 s ahead of its first packet, so older audio cannot be anchored honestly.
     * A server that accepts more says so with `max_start_age_ms` in its hello.
     */
    val defaultStartAgeMs: Double = 1000.0,
    /** OkHttp's queue stays short: whatever is in it is lost with the socket, unlike the ring. */
    val maxQueuedBytes: Long = 8_000,
    /** Above this, sync and align would wait behind audio and report a stale time. */
    val backedUpBytes: Long = 2_000,
    /**
     * Packets on their way, unconfirmed. Kernel buffers hide a stall from [maxQueuedBytes], and a
     * stall released all at once is what trips the server's rate limit, so the window stays well
     * under its 300-packet burst. About 1.5 s, which still allows 1 s of latency at full rate.
     */
    val maxInFlight: Long = 75,
    /** About 1 s: more packets than this unconfirmed means the path is backed up. */
    val alignMaxUnacked: Long = 50,
    val alignMaxFrameAgeMs: Double = 500.0,
    val packetsPerSecond: Double = 55.0,
    val packetBurst: Double = 25.0,
    val syncIntervalMs: Long = 10_000,
    /** During a pause this is how the phone learns of the resume, so it bounds the delay. */
    val pausedSyncIntervalMs: Long = 3_000,
    /** The server closes the stream above 2000 ms, so such a sample is never reported. */
    val maxSyncRttMs: Double = 1800.0,
    val maxSyncRetries: Int = 8,
    val handshakeTimeoutMs: Long = 15_000,
    /**
     * Silence that means the socket is lost, since a stall without a close only ends when TCP gives
     * up. Acks come every 0.5 s while audio flows, and the window's probe answers within 1.5 s when
     * they don't, so 6 s is plenty. It only applies once the stream is confirmed: until then the
     * server may be busy opening the worker link.
     */
    val silentSocketMs: Double = 6_000.0,
    /** Muted, or with nothing to send, only the sync every 10 s answers. */
    val quietSocketMs: Double = 15_000.0,
    val capturingWithinMs: Double = 2_000.0,
    val watchdogIntervalMs: Long = 1_000,
)

enum class Phase { IDLE, CONNECTING, LIVE, WAITING, STOPPED }

data class StreamState(
    val phase: Phase,
    val status: String,
    val warning: String?,
    val muted: Boolean,
    val mode: String?,
    val paused: Boolean = false,
) {
    val running: Boolean get() = phase != Phase.IDLE && phase != Phase.STOPPED
}

data class StreamStats(
    val framesCaptured: Long,
    val framesSent: Long,
    val framesLost: Long,
    val framesBuffered: Int,
    val reconnects: Long,
)

/**
 * The client side of /ws/v1/sessions/{id}/audio, without any Android dependency. Every method must
 * run on the [Scheduler] thread. See connect, sync, start and align in apps/web/src/audio.ts and
 * `audio_socket` in apps/api/dungeonbot/realtime.py.
 */
class AudioStream(
    private val sessionId: String,
    private val deviceId: String,
    private val transport: Transport,
    private val clock: MonotonicClock,
    private val scheduler: Scheduler,
    private val onState: (StreamState) -> Unit,
    private val config: StreamConfig = StreamConfig(),
    private val newId: () -> String = { UUID.randomUUID().toString() },
    private val random: () -> Double = Random.Default::nextDouble,
) {
    private val ring = CaptureRing(config.ringFrames)
    private val pacer = Pacer(config.packetsPerSecond, config.packetBurst)
    private var socket: StreamSocket? = null
    private var generation = 0
    private var running = false
    private var opening = false
    private var userMuted = false
    private var held = false

    /** The server said the session is not live. The user's own mute stays separate from this. */
    private var sessionPaused = false
    private var aligned = false
    private var anchored = false
    private var needsAlignment = false
    private var confirmed = false
    private var sequence = 0L
    private var lastAcked = -1L
    private val syncMarks = HashMap<String, Long>()
    private var retry = 0
    private var syncRetries = 0
    private var refusedHandshakes = 0
    private var cleanCloses = 0
    private var deviceBusySince: Double? = null
    private var lastInboundMs = 0.0
    private var lastFrameMs = Double.NEGATIVE_INFINITY
    private var startAgeMs = config.defaultStartAgeMs
    private var reconnectTimer: Cancellable? = null
    private var syncTimer: Cancellable? = null
    private var handshakeTimer: Cancellable? = null
    private var watchdogTimer: Cancellable? = null
    private var captured = 0L
    private var sent = 0L
    private var reconnects = 0L
    private var state = StreamState(Phase.IDLE, "Microphone arrêté", null, false, null)

    private val muted: Boolean get() = userMuted || held || sessionPaused
    val current: StreamState get() = state
    val stats: StreamStats
        get() = StreamStats(captured, sent, ring.lostFrames, ring.pending, reconnects)

    fun start(muted: Boolean = false) {
        if (running) return
        running = true
        userMuted = muted
        publish(Phase.CONNECTING, "Connexion audio…")
        open()
    }

    fun stop() {
        running = false
        generation++
        opening = false
        cancelTimers()
        ring.clear()
        socket?.let {
            it.sendText(control("close"))
            it.close(1000)
        }
        socket = null
        publish(Phase.STOPPED, "Capture arrêtée", warning = null)
    }

    fun setMuted(value: Boolean) = changeMute { userMuted = value }

    /** Native capture steps aside while the page records with getUserMedia. */
    fun setHeld(value: Boolean) = changeMute { held = value }

    fun onFrame(frame: Frame) {
        captured++
        if (!running || muted) return
        lastFrameMs = clock.nowMs()
        ring.add(frame)
        pump()
    }

    /** The network came back: don't wait for the end of the backoff. */
    fun networkAvailable() {
        if (!running || reconnectTimer == null) return
        reconnectTimer?.cancel()
        reconnectTimer = null
        retry = 0
        open()
    }

    /** The default network changed, so the current socket is bound to one that is gone. */
    fun networkChanged() = dropSocket(immediately = true)

    private fun changeMute(change: () -> Unit) {
        val before = muted
        change()
        val now = muted
        if (before != now) {
            lastInboundMs = clock.nowMs() // The silence allowed just changed: start counting anew.
            if (now) {
                ring.clear() // Nothing captured before a mute may leave the phone after it.
            } else {
                needsAlignment = true
                lastAcked = lastSent()
            }
            if (aligned) socket?.sendText(control(if (now) "mute" else "unmute"))
        }
        publishRunning()
    }

    private fun open() {
        if (!running || socket != null || opening) return
        val current = ++generation
        opening = true
        transport.fetchTicket(sessionId, deviceId) { result ->
            scheduler.post { if (current == generation) onTicket(current, result) }
        }
    }

    private fun onTicket(current: Int, result: TicketResult) {
        opening = false
        when (result) {
            is TicketResult.Granted -> {
                aligned = false
                anchored = false
                confirmed = false
                syncRetries = 0
                syncMarks.clear()
                startAgeMs = config.defaultStartAgeMs
                socket = transport.open(sessionId, result.ticket, events(current))
                handshakeTimer = scheduler.schedule(config.handshakeTimeoutMs) {
                    if (current == generation && !aligned) dropSocket(immediately = false)
                }
            }
            is TicketResult.Failed -> {
                if (ReconnectPolicy.afterTicket(result.status) == Next.STOP) {
                    finish(result.detail ?: REFUSED)
                } else {
                    publish(Phase.WAITING, "Audio indisponible", result.detail ?: DISCONNECTED)
                    retryIn(ReconnectPolicy.delayMs(retry++, random()))
                }
            }
        }
    }

    private fun events(current: Int) = object : SocketEvents {
        override fun onText(text: String) = onThread { handle(text) }
        override fun onClosed(code: Int) = onThread { closed(code, null) }
        override fun onFailure(httpStatus: Int?) = onThread { closed(null, httpStatus) }
        private fun onThread(task: () -> Unit) = scheduler.post { if (current == generation) task() }
    }

    private fun handle(text: String) {
        lastInboundMs = clock.nowMs()
        val event = Json.parseToJsonElement(text).jsonObject
        when (event.string("type")) {
            "hello" -> {
                deviceBusySince = null
                event.number("max_start_age_ms")?.let { startAgeMs = it }
                sendSync()
            }
            "sync" -> onSync(event)
            "sync_ack" -> onSyncAck(event)
            "connected" -> {
                confirmed = true
                retry = 0
                refusedHandshakes = 0
                cleanCloses = 0
                state = state.copy(mode = event.string("mode"))
                publishRunning(clearWarning = true)
            }
            "ack" -> event["sequence"]?.jsonPrimitive?.longOrNull?.let(::confirm)
            "capture_state" -> applySessionStatus(event.string("state"))
            "gap" -> warn("Fragment audio perdu : ${event.string("reason")}")
            "error" -> warn(event.string("detail"))
            "flow_control" -> warn("Worker saturé : fragment perdu.")
        }
    }

    /** The server read every packet up to [sequence]. */
    private fun confirm(sequence: Long) {
        lastAcked = sequence
        ring.ack(sequence)
        pump()
    }

    private fun sendSync() {
        val id = newId()
        if (anchored) syncMarks[id] = lastSent()
        socket?.sendText(
            buildJsonObject {
                put("type", "sync")
                put("id", id)
                put("client_send", clock.nowMs())
            }.toString(),
        )
    }

    private fun onSync(event: JsonObject) {
        val received = clock.nowMs()
        // The server reads in order, so this echo also proves that it read what preceded the sync.
        // Unlike acks it works when no audio is being relayed, such as during a session pause.
        syncMarks.remove(event.string("id"))?.let(::confirm)
        val rtt = received - (event.number("client_send") ?: return) -
            ((event.number("server_send") ?: return) - (event.number("server_recv") ?: return))
        if (rtt > config.maxSyncRttMs) {
            if (aligned) return // The next periodic sync will do; the clock is already known.
            if (syncRetries++ < config.maxSyncRetries) sendSync() else dropSocket(immediately = false)
            return
        }
        socket?.sendText(
            buildJsonObject {
                put("type", "sync_result")
                put("id", event.string("id"))
                put("client_recv", received)
            }.toString(),
        )
    }

    /**
     * Pausing counts as muting: nothing captured meanwhile is kept, so nothing of it can leave later,
     * and resuming needs a fresh anchor. A server that never sends a status changes nothing here.
     */
    private fun applySessionStatus(status: String?) {
        when (status) {
            null -> return
            "STOPPING", "ENDED" -> return finish("La partie est terminée.")
            "LIVE" -> if (!sessionPaused) return
            else -> if (sessionPaused) return
        }
        changeMute { sessionPaused = status != "LIVE" }
        syncTimer?.cancel()
        if (aligned) scheduleSync()
    }

    private fun onSyncAck(event: JsonObject) {
        applySessionStatus(event.string("session_status"))
        if (!running) return
        if (event["reliable"]?.jsonPrimitive?.booleanOrNull != true) {
            if (syncRetries++ < config.maxSyncRetries) {
                sendSync()
            } else {
                warn("Synchronisation incertaine : flux interrompu.")
                dropSocket(immediately = false)
            }
            return
        }
        syncRetries = 0
        // Every reliable sync also schedules an align: it is the server's drift probe.
        needsAlignment = true
        if (!aligned) {
            aligned = true
            handshakeTimer?.cancel()
            if (muted) socket?.sendText(control("mute"))
            scheduleSync()
            scheduleWatchdog()
            publishRunning()
        }
        pump()
    }

    private fun scheduleSync() {
        val current = generation
        val interval = if (sessionPaused) config.pausedSyncIntervalMs else config.syncIntervalMs
        syncTimer = scheduler.schedule(interval) {
            if (current == generation) {
                socket?.let { if (!backedUp(it)) sendSync() }
                scheduleSync()
            }
        }
    }

    private fun scheduleWatchdog() {
        val current = generation
        watchdogTimer = scheduler.schedule(config.watchdogIntervalMs) {
            if (current == generation && socket != null) {
                val now = clock.nowMs()
                if (now - lastInboundMs >= silenceAllowed(now)) {
                    dropSocket(immediately = true)
                } else {
                    scheduleWatchdog()
                }
            }
        }
    }

    private fun silenceAllowed(now: Double): Double {
        val capturing = !muted && now - lastFrameMs <= config.capturingWithinMs
        return if (confirmed && capturing) config.silentSocketMs else config.quietSocketMs
    }

    /**
     * Gives up on the socket without waiting for it: on a dead network its close may take minutes.
     * Its events are detached, and the ring sends again whatever it never confirmed.
     */
    private fun dropSocket(immediately: Boolean) {
        val dead = socket ?: return
        generation++
        dead.cancel()
        closed(null, null, immediately)
    }

    /** A sync queues behind audio on this socket, so sending one now would only measure the stall. */
    private fun backedUp(out: StreamSocket): Boolean =
        ring.pending > 1 || out.queuedBytes() > config.backedUpBytes

    private fun pump() {
        val out = socket ?: return
        if (!aligned || muted) return
        val now = clock.nowMs()
        if (!anchored) {
            ring.dropCapturedBefore(now - startAgeMs)
            sendAnchor(out, "start", ring.unsent() ?: return)
            anchored = true
            needsAlignment = false
            lastAcked = lastSent()
        }
        while (true) {
            val first = ring.unsent() ?: break
            if (inFlight() >= config.maxInFlight) {
                if (syncMarks.isEmpty()) sendSync()
                break
            }
            if (out.queuedBytes() > config.maxQueuedBytes || !pacer.take(now)) break
            if (needsAlignment && canAlign(out, first, now)) {
                sendAnchor(out, "align", first)
                needsAlignment = false
            }
            sendNext(out, first)
        }
        if (confirmed && state.phase != Phase.LIVE) publishRunning()
    }

    /** An align states when the next frame was captured, so it has to be that fresh frame. */
    private fun canAlign(out: StreamSocket, frame: Frame, now: Double): Boolean =
        !backedUp(out) &&
            inFlight() <= config.alignMaxUnacked &&
            now - frame.captureMs <= config.alignMaxFrameAgeMs

    private fun sendNext(out: StreamSocket, first: Frame) {
        val second = ring.unsent(1)
        val merge = second != null && second.sampleIndex == first.endSample &&
            first.samples + second.samples <= MAX_PACKET_SAMPLES
        val pcm = if (merge) first.pcm + second!!.pcm else first.pcm
        out.sendBinary(encodePacket(sequence, first.sampleIndex, pcm))
        val count = if (merge) 2 else 1
        ring.markSent(count, sequence)
        sent += count
        sequence = (sequence + 1) and 0xFFFFFFFFL
    }

    private fun sendAnchor(out: StreamSocket, type: String, frame: Frame) {
        out.sendText(
            buildJsonObject {
                put("type", type)
                put("client_time", frame.captureMs)
                // A long on purpose: the server rejects a JSON float here.
                put("sample_index", frame.sampleIndex)
            }.toString(),
        )
    }

    private fun closed(code: Int?, httpStatus: Int?, immediately: Boolean = false) {
        socket = null
        cancelTimers()
        aligned = false
        anchored = false
        confirmed = false
        ring.rewind()
        if (code != null && ReconnectPolicy.afterClose(code) == Next.STOP) return finish(REFUSED)
        if (code == 1000 && ++cleanCloses >= ReconnectPolicy.MAX_CLEAN_CLOSES) {
            return finish("La partie est terminée.")
        }
        if (httpStatus != null && ++refusedHandshakes >= ReconnectPolicy.MAX_REFUSED_HANDSHAKES) {
            return finish(REFUSED)
        }
        if (code == 4409) {
            val since = deviceBusySince ?: clock.nowMs().also { deviceBusySince = it }
            if (clock.nowMs() - since > ReconnectPolicy.DEVICE_RELEASE_MS) {
                return finish("Micro déjà actif sur une autre connexion.")
            }
        }
        reconnects++
        publish(Phase.WAITING, "Audio déconnecté", DISCONNECTED)
        if (immediately) open() else retryIn(ReconnectPolicy.delayMs(retry++, random()))
    }

    private fun retryIn(delayMs: Long) {
        val current = generation
        reconnectTimer = scheduler.schedule(delayMs) {
            if (current == generation) {
                reconnectTimer = null
                open()
            }
        }
    }

    /** A final refusal: the microphone must stop until someone acts on it. */
    private fun finish(warning: String) {
        running = false
        generation++
        cancelTimers()
        ring.clear()
        socket?.let {
            it.sendText(control("close"))
            it.close(1000)
        }
        socket = null
        publish(Phase.STOPPED, "Capture arrêtée", warning)
    }

    private fun cancelTimers() {
        listOf(reconnectTimer, syncTimer, handshakeTimer, watchdogTimer).forEach { it?.cancel() }
        reconnectTimer = null
        syncTimer = null
        handshakeTimer = null
        watchdogTimer = null
    }

    private fun lastSent(): Long = (sequence - 1) and 0xFFFFFFFFL

    private fun inFlight(): Long = (lastSent() - lastAcked) and 0xFFFFFFFFL

    private fun warn(text: String?) {
        if (text != null && state.warning != text) emit(state.copy(warning = text))
    }

    private fun publishRunning(clearWarning: Boolean = false) {
        if (!running) return emit(state.copy(muted = userMuted))
        val warning = if (clearWarning) null else state.warning
        when {
            sessionPaused -> publish(Phase.LIVE, "Partie en pause", warning)
            muted -> publish(Phase.LIVE, "Mon enregistrement en pause", warning)
            confirmed -> publish(Phase.LIVE, "CAPTURE EN COURS", warning)
            aligned -> publish(Phase.CONNECTING, "Reprise du microphone…", warning)
        }
    }

    private fun publish(phase: Phase, status: String, warning: String? = state.warning) {
        emit(
            state.copy(
                phase = phase,
                status = status,
                warning = warning,
                muted = userMuted,
                paused = sessionPaused,
            ),
        )
    }

    private fun emit(next: StreamState) {
        if (next == state) return
        state = next
        onState(next)
    }

    private fun control(type: String) = buildJsonObject { put("type", type) }.toString()

    private fun JsonObject.string(key: String) = this[key]?.jsonPrimitive?.contentOrNull
    private fun JsonObject.number(key: String) = this[key]?.jsonPrimitive?.doubleOrNull

    private companion object {
        const val REFUSED =
            "Flux refusé ou accès expiré. Vérifiez vos consentements et préparez à nouveau le microphone."
        const val DISCONNECTED =
            "Reconnexion en cours. Une coupure longue ne sera pas récupérée."
    }
}
