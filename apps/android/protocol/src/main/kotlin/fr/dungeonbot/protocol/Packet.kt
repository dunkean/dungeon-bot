package fr.dungeonbot.protocol

import java.nio.ByteBuffer
import java.nio.ByteOrder

const val SAMPLE_RATE = 16000
const val FRAME_SAMPLES = 320
const val MAX_PACKET_SAMPLES = 640
const val HEADER_BYTES = 18
private const val SAMPLES_PER_MS = SAMPLE_RATE / 1000.0

/** One captured frame. [captureMs] is the time of its first sample on the [MonotonicClock]. */
class Frame(val pcm: ByteArray, val sampleIndex: Long, val captureMs: Double) {
    val samples: Int get() = pcm.size / 2
    val endSample: Long get() = sampleIndex + samples
}

/**
 * Same bytes as `encodePacket` in apps/web/src/audio.ts and `AudioPacket.encode` in the contracts:
 * "DBOT", version 1, flags 0, u32 sequence, u64 sample index, little endian, then PCM16.
 */
fun encodePacket(sequence: Long, sampleIndex: Long, pcm: ByteArray): ByteArray {
    val buffer = ByteBuffer.allocate(HEADER_BYTES + pcm.size).order(ByteOrder.LITTLE_ENDIAN)
    buffer.put(byteArrayOf(68, 66, 79, 84)).put(1).put(0)
    buffer.putInt((sequence and 0xFFFFFFFFL).toInt()).putLong(sampleIndex).put(pcm)
    return buffer.array()
}

/** Keeps the sample index of a device increasing across restarts: time away counts as samples. */
fun resumedSampleIndex(previousEnd: Long, awayMs: Double): Long =
    previousEnd + (awayMs.coerceAtLeast(0.0) * SAMPLES_PER_MS).toLong()

/** RMS of little-endian PCM16 on a 0..1 scale, as the browser worklet reports it. */
fun rmsOf(pcm: ByteArray): Double {
    val shorts = ByteBuffer.wrap(pcm).order(ByteOrder.LITTLE_ENDIAN).asShortBuffer()
    var power = 0.0
    val count = shorts.remaining()
    for (i in 0 until count) {
        val x = shorts.get(i) / 32768.0
        power += x * x
    }
    return if (count == 0) 0.0 else kotlin.math.sqrt(power / count)
}
