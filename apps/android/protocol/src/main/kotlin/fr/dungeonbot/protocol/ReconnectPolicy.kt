package fr.dungeonbot.protocol

import kotlin.math.min

enum class Next { RETRY, STOP }

/**
 * What to do after a failure. Mirrors apps/web/src/audio.ts: 4400, 4401 and 4403 are final refusals,
 * 1013 (compute unavailable or a transient stream problem), 4409 (the server still believes in our
 * previous socket) and network losses reconnect with a bounded backoff.
 */
object ReconnectPolicy {
    private val FINAL_CLOSES = setOf(4400, 4401, 4403)
    private val FINAL_TICKETS = setOf(401, 403, 404, 409)
    private const val BASE_MS = 500L
    private const val MAX_MS = 2000L

    /** Share of the delay left to chance, so that phones cut together do not retry in lockstep. */
    private const val JITTER = 0.25

    /**
     * The server reports refusals with close codes. A bare HTTP 403 comes from something in front of
     * it, or from an older server, so it may clear by itself: keep trying for about a minute.
     */
    const val MAX_REFUSED_HANDSHAKES = 30

    /** How long another connection may hold this device, as DEVICE_RELEASE_MS in audio.ts. */
    const val DEVICE_RELEASE_MS = 90_000.0

    /** A server closing cleanly with 1000 means the session ended; a few in a row confirm it. */
    const val MAX_CLEAN_CLOSES = 3

    fun afterClose(code: Int): Next = if (code in FINAL_CLOSES) Next.STOP else Next.RETRY

    fun afterTicket(status: Int?): Next = if (status in FINAL_TICKETS) Next.STOP else Next.RETRY

    /** 500 ms doubling up to 2 s, as in the browser. [random] is in 0..1; 1 gives the full delay. */
    fun delayMs(attempt: Int, random: Double = 1.0): Long {
        val delay = min(MAX_MS, BASE_MS shl attempt.coerceIn(0, 10))
        return (delay * (1 - JITTER + JITTER * random)).toLong()
    }
}
