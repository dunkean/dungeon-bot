package fr.dungeonbot.protocol

/**
 * Bounded memory of recent frames, oldest first: acknowledged frames leave, frames sent but not yet
 * acknowledged stay so that a new socket can send them again, and the rest wait for the network.
 * Audio stays in RAM only, and is forgotten on mute and stop.
 */
class CaptureRing(private val capacity: Int) {
    private class Entry(val frame: Frame, var sequence: Long = -1)

    private val entries = ArrayDeque<Entry>()
    private var sent = 0

    /** Frames dropped before the server could have received them. */
    var lostFrames = 0L
        private set

    val pending: Int get() = entries.size - sent
    val size: Int get() = entries.size

    fun add(frame: Frame) {
        if (entries.size == capacity) dropOldest()
        entries.addLast(Entry(frame))
    }

    fun unsent(offset: Int = 0): Frame? = entries.getOrNull(sent + offset)?.frame

    fun markSent(count: Int, sequence: Long) {
        repeat(count) { entries[sent++].sequence = sequence }
    }

    /** The server received every packet up to [sequence]. */
    fun ack(sequence: Long) {
        while (sent > 0 && !isAfter(entries.first().sequence, sequence)) {
            entries.removeFirst()
            sent--
        }
    }

    /** The socket died: whatever it did not acknowledge has to be sent again. */
    fun rewind() {
        sent = 0
    }

    fun dropCapturedBefore(ms: Double) {
        while (entries.isNotEmpty() && entries.first().frame.captureMs < ms) dropOldest()
    }

    fun clear() {
        entries.clear()
        sent = 0
    }

    private fun dropOldest() {
        entries.removeFirst()
        if (sent > 0) sent-- else lostFrames++
    }

    private fun isAfter(a: Long, b: Long): Boolean {
        val step = (a - b) and 0xFFFFFFFFL
        return step != 0L && step < 0x80000000L
    }
}

/**
 * Keeps packets under the server's token bucket (60 per second) and, by bursting little, under its
 * 50-packet relay queue. Live audio needs 50 per second, so catch-up relies on two-frame packets.
 */
class Pacer(private val perSecond: Double, private val burst: Double) {
    private var tokens = burst
    private var lastMs = Double.NaN

    fun take(nowMs: Double): Boolean {
        if (!lastMs.isNaN()) tokens = minOf(burst, tokens + (nowMs - lastMs) / 1000 * perSecond)
        lastMs = nowMs
        if (tokens < 1) return false
        tokens -= 1
        return true
    }
}

/** Samples actually captured against wall time. A healthy capture stays very close to 1.0. */
class RateMeter(private val startMs: Double) {
    private var samples = 0L
    private var windowSamples = 0L
    private var windowMs = startMs

    fun add(count: Int) {
        samples += count
        windowSamples += count
    }

    fun totalRatio(nowMs: Double): Double = ratio(samples, nowMs - startMs)

    /** Ratio since the previous call. */
    fun windowRatio(nowMs: Double): Double {
        val value = ratio(windowSamples, nowMs - windowMs)
        windowSamples = 0
        windowMs = nowMs
        return value
    }

    private fun ratio(count: Long, elapsedMs: Double): Double =
        if (elapsedMs <= 0) 0.0 else count / (elapsedMs / 1000 * SAMPLE_RATE)
}
