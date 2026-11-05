package fr.dungeonbot.android

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.AudioTimestamp
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.AudioEffect
import android.media.audiofx.AutomaticGainControl
import android.media.audiofx.NoiseSuppressor
import android.os.Process
import android.util.Log
import fr.dungeonbot.protocol.FRAME_SAMPLES
import fr.dungeonbot.protocol.Frame
import fr.dungeonbot.protocol.MonotonicClock
import fr.dungeonbot.protocol.SAMPLE_RATE
import fr.dungeonbot.protocol.resumedSampleIndex
import kotlin.math.abs

/**
 * 16 kHz mono PCM16 from VOICE_RECOGNITION with effects off, matching the browser's defaults.
 * The sample index only ever grows: time without a recorder counts as samples, so a restart cannot
 * move it backwards.
 */
class AudioCapture(
    startSample: Long,
    private val clock: MonotonicClock,
    private val onFrame: (Frame) -> Unit,
    private val onRecorderChange: (Int?) -> Unit,
) {
    @Volatile
    private var running = false

    @Volatile
    var nextSample = startSample
        private set

    private var thread: Thread? = null
    private var stoppedAtMs = Double.NaN

    fun start() {
        if (running) return
        if (!stoppedAtMs.isNaN()) skipTimeAway(stoppedAtMs)
        running = true
        thread = Thread(::run, "dbot-capture").also { it.start() }
    }

    fun stop() {
        running = false
        thread?.join(1000)
        thread = null
        stoppedAtMs = clock.nowMs()
    }

    private fun skipTimeAway(sinceMs: Double) {
        nextSample = resumedSampleIndex(nextSample, clock.nowMs() - sinceMs)
    }

    private fun run() {
        Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO)
        while (running) {
            val brokeAtMs = capture()
            if (!running) return
            // The recorder died (audio server restart, device change): open a new one.
            try {
                Thread.sleep(RETRY_MS)
            } catch (_: InterruptedException) {
                return
            }
            skipTimeAway(brokeAtMs)
        }
    }

    @SuppressLint("MissingPermission") // MicService only runs once RECORD_AUDIO is granted.
    private fun capture(): Double {
        val minimum = AudioRecord.getMinBufferSize(SAMPLE_RATE, CHANNEL, ENCODING)
        val record = try {
            AudioRecord.Builder()
                .setAudioSource(MediaRecorder.AudioSource.VOICE_RECOGNITION)
                .setAudioFormat(
                    AudioFormat.Builder().setSampleRate(SAMPLE_RATE).setChannelMask(CHANNEL)
                        .setEncoding(ENCODING).build(),
                )
                .setBufferSizeInBytes(maxOf(minimum, BUFFER_BYTES))
                .build()
        } catch (error: Exception) {
            Log.w(TAG, "recorder refused: ${error.javaClass.simpleName}")
            return clock.nowMs()
        }
        val effects = disableEffects(record.audioSessionId)
        try {
            if (record.state != AudioRecord.STATE_INITIALIZED) return clock.nowMs()
            record.startRecording()
            if (record.recordingState != AudioRecord.RECORDSTATE_RECORDING) return clock.nowMs()
            onRecorderChange(record.audioSessionId)
            read(record)
        } catch (error: IllegalStateException) {
            Log.w(TAG, "recorder failed: ${error.javaClass.simpleName}")
        } finally {
            onRecorderChange(null)
            effects.forEach { it.release() }
            try {
                record.stop()
            } catch (_: IllegalStateException) {
                // Already stopped by the failure that brought us here.
            }
            record.release()
        }
        return clock.nowMs()
    }

    private fun read(record: AudioRecord) {
        val buffer = ByteArray(FRAME_BYTES)
        val timestamp = AudioTimestamp()
        var position = 0L
        var frames = 0
        var originMs = Double.NaN // Clock time of the recorder's frame position 0.
        while (running) {
            // Read exactly one frame: a whole hardware buffer could exceed what the server accepts.
            var filled = 0
            while (filled < FRAME_BYTES) {
                val count = record.read(buffer, filled, FRAME_BYTES - filled, AudioRecord.READ_BLOCKING)
                if (count < 0) return Log.w(TAG, "read error $count").let { }
                if (!running) return
                filled += count
            }
            val now = clock.nowMs()
            if (frames++ % TIMESTAMP_EVERY == 0 &&
                record.getTimestamp(timestamp, AudioTimestamp.TIMEBASE_BOOTTIME) == AudioRecord.SUCCESS
            ) {
                originMs = timestamp.nanoTime / 1e6 - timestamp.framePosition * MS_PER_SAMPLE
            }
            val readAt = now - FRAME_SAMPLES * MS_PER_SAMPLE
            val stamped = originMs + position * MS_PER_SAMPLE
            // Some recorders report nonsense: the time of the read is then close enough.
            val captureMs = if (abs(stamped - readAt) <= MAX_STAMP_ERROR_MS) stamped else readAt
            onFrame(Frame(buffer.copyOf(), nextSample, captureMs))
            nextSample += FRAME_SAMPLES
            position += FRAME_SAMPLES
        }
    }

    /** VOICE_RECOGNITION should be unprocessed, but a skin may attach effects to it by default. */
    private fun disableEffects(session: Int): List<AudioEffect> {
        val effects = mutableListOf<AudioEffect>()
        try {
            if (AutomaticGainControl.isAvailable()) AutomaticGainControl.create(session)?.let(effects::add)
            if (NoiseSuppressor.isAvailable()) NoiseSuppressor.create(session)?.let(effects::add)
            if (AcousticEchoCanceler.isAvailable()) AcousticEchoCanceler.create(session)?.let(effects::add)
            effects.forEach { it.enabled = false }
        } catch (error: Exception) {
            Log.w(TAG, "effects unavailable: ${error.javaClass.simpleName}")
        }
        return effects
    }

    private companion object {
        const val TAG = "DungeonBotMic"
        const val CHANNEL = AudioFormat.CHANNEL_IN_MONO
        const val ENCODING = AudioFormat.ENCODING_PCM_16BIT
        const val FRAME_BYTES = FRAME_SAMPLES * 2
        const val BUFFER_BYTES = SAMPLE_RATE * 2 // One second, so a delayed thread loses nothing.
        const val MS_PER_SAMPLE = 1000.0 / SAMPLE_RATE
        const val TIMESTAMP_EVERY = 25
        const val MAX_STAMP_ERROR_MS = 500.0
        const val RETRY_MS = 500L
    }
}
