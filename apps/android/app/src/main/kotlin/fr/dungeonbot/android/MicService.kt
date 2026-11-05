package fr.dungeonbot.android

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.AudioManager
import android.media.AudioRecordingConfiguration
import android.net.ConnectivityManager
import android.net.Network
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.util.Log
import android.webkit.CookieManager
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import fr.dungeonbot.protocol.AudioStream
import fr.dungeonbot.protocol.Cancellable
import fr.dungeonbot.protocol.Frame
import fr.dungeonbot.protocol.MonotonicClock
import fr.dungeonbot.protocol.OkHttpTransport
import fr.dungeonbot.protocol.Phase
import fr.dungeonbot.protocol.RateMeter
import fr.dungeonbot.protocol.Scheduler
import fr.dungeonbot.protocol.StreamState
import fr.dungeonbot.protocol.resumedSampleIndex
import fr.dungeonbot.protocol.rmsOf
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.TimeUnit

/**
 * Owns the microphone once started: capture, reconnection and the audio protocol all live here, so
 * nothing depends on the WebView, which Android may suspend with the screen off.
 */
class MicService : Service() {
    private val executor = Executors.newSingleThreadScheduledExecutor { Thread(it, "dbot-stream") }
    private val scheduler = object : Scheduler {
        override fun post(task: () -> Unit) {
            try {
                executor.execute(task)
            } catch (_: RejectedExecutionException) {
                // A late socket callback after onDestroy: nobody is left to care.
            }
        }

        override fun schedule(delayMs: Long, task: () -> Unit): Cancellable {
            val future = try {
                executor.schedule(task, delayMs, TimeUnit.MILLISECONDS)
            } catch (_: RejectedExecutionException) {
                return Cancellable { }
            }
            return Cancellable { future.cancel(false) }
        }
    }

    /** Same clock as AudioTimestamp.TIMEBASE_BOOTTIME; unlike the wall clock it cannot jump. */
    private val clock = MonotonicClock { SystemClock.elapsedRealtimeNanos() / 1e6 }
    private val main = Handler(Looper.getMainLooper())
    private lateinit var store: LinkStore
    private var stream: AudioStream? = null
    private var capture: AudioCapture? = null
    private var sessionId: String? = null
    private var deviceId: String? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null
    private var network: Network? = null
    private var ticks = 0
    private var meter: RateMeter? = null
    private var shownNotification = ""

    @Volatile
    private var level = 0.0

    @Volatile
    private var recorderSession: Int? = null

    @Volatile
    private var silenced = false

    private val networkCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(available: Network) {
            scheduler.post {
                val changed = network != null && network != available
                network = available
                if (changed) stream?.networkChanged()
                stream?.networkAvailable()
            }
        }

        override fun onLost(lost: Network) {
            scheduler.post { if (network == lost) network = null }
        }
    }

    private val recordingCallback = object : AudioManager.AudioRecordingCallback() {
        override fun onRecordingConfigChanged(configs: MutableList<AudioRecordingConfiguration>) {
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return
            val own = configs.firstOrNull { it.clientAudioSessionId == recorderSession } ?: return
            if (own.isClientSilenced != silenced) {
                silenced = own.isClientSilenced
                Log.i(TAG, "silenced=$silenced")
            }
        }
    }

    private val tick = object : Runnable {
        override fun run() {
            scheduler.post(::onTick)
            main.postDelayed(this, TICK_MS)
        }
    }

    private val releaseHold = Runnable { setHeld(false) }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        store = LinkStore(this)
        val channel = NotificationChannel(
            CHANNEL,
            getString(R.string.channel_name),
            NotificationManager.IMPORTANCE_LOW,
        )
        getSystemService(NotificationManager::class.java).createNotificationChannel(channel)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_START -> start(
                intent.getStringExtra(EXTRA_SESSION),
                intent.getStringExtra(EXTRA_DEVICE),
                intent.getBooleanExtra(EXTRA_MUTED, false),
            )
            ACTION_STOP -> stop(null)
            ACTION_MUTE -> setMuted(intent.getBooleanExtra(EXTRA_MUTED, false))
            ACTION_TOGGLE_MUTE -> command { stream?.let { it.setMuted(!it.current.muted) } }
            ACTION_HOLD -> setHeld(intent.getBooleanExtra(EXTRA_ACTIVE, false))
            else -> stopSelf(startId)
        }
        // Never restarted by the system: Android 14 refuses a microphone service from the background.
        return START_NOT_STICKY
    }

    private fun start(session: String?, device: String?, muted: Boolean) {
        if (session == null || device == null) return stopSelf()
        // Android kills the app if this does not happen right after startForegroundService().
        val notification = buildNotification(getString(R.string.notification_title), "Connexion audio…", muted)
        try {
            ServiceCompat.startForeground(
                this,
                NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE,
            )
        } catch (error: RuntimeException) {
            Log.w(TAG, "foreground refused: ${error.javaClass.simpleName}")
            MicHub.publish(
                MicHub.stateJson(
                    false, "Capture arrêtée", getString(R.string.mic_needs_visible),
                    muted, null, 0.0, null, null,
                ),
            )
            stopSelf()
            return
        }
        if (session == sessionId && device == deviceId && stream != null) {
            command { publishState() }
            return
        }
        if (stream != null) stopCapture(null)
        begin(session, device, muted)
    }

    private fun begin(session: String, device: String, muted: Boolean) {
        val origin = store.link?.origin ?: return stop(null)
        sessionId = session
        deviceId = device
        acquireLocks()
        val transport = OkHttpTransport(origin, { CookieManager.getInstance().getCookie(origin) })
        val created = AudioStream(session, device, transport, clock, scheduler, ::onStreamState)
        stream = created
        capture = AudioCapture(firstSample(session, device), clock, ::onCapturedFrame) {
            recorderSession = it
            if (it == null) silenced = false
        }
        meter = RateMeter(clock.nowMs())
        scheduler.post { created.start(muted) }
        capture?.start()
        getSystemService(ConnectivityManager::class.java).registerDefaultNetworkCallback(networkCallback)
        getSystemService(AudioManager::class.java).registerAudioRecordingCallback(recordingCallback, main)
        main.post(tick)
        Log.i(TAG, "capture started")
    }

    private fun firstSample(session: String, device: String): Long {
        val (end, atWallMs) = store.sampleEnd(session, device) ?: return 0
        return resumedSampleIndex(end, (System.currentTimeMillis() - atWallMs).toDouble())
    }

    private fun onCapturedFrame(frame: Frame) {
        level = rmsOf(frame.pcm)
        scheduler.post {
            meter?.add(frame.samples)
            stream?.onFrame(frame)
        }
    }

    private fun onStreamState(state: StreamState) {
        if (state.phase == Phase.STOPPED && state.warning != null) {
            main.post { stop(state.warning) }
        }
        publishState()
    }

    private fun onTick() {
        ticks++
        publishState()
        if (ticks % LOG_EVERY_TICKS == 0) logRate()
    }

    /** The owner's key number: captured samples against wall time. Never logs audio or secrets. */
    private fun logRate() {
        val now = clock.nowMs()
        val stats = stream?.stats ?: return
        val rate = meter ?: return
        val window = rate.windowRatio(now)
        Log.i(
            TAG,
            "rate window=%.4f total=%.4f sent=%d lost=%d buffered=%d reconnects=%d silenced=%b".format(
                window, rate.totalRatio(now), stats.framesSent, stats.framesLost,
                stats.framesBuffered, stats.reconnects, silenced,
            ),
        )
        val session = sessionId ?: return
        val device = deviceId ?: return
        capture?.let { store.saveSampleEnd(session, device, it.nextSample, System.currentTimeMillis()) }
    }

    private fun publishState() {
        val current = stream?.current ?: return
        val warning = current.warning ?: if (silenced) getString(R.string.mic_silenced) else null
        val level = if (current.muted || current.paused) 0.0 else level
        MicHub.publish(
            MicHub.stateJson(
                current.running, current.status, warning, current.muted, current.mode, level,
                sessionId, deviceId,
            ),
        )
        val title = getString(
            when {
                current.paused -> R.string.notification_paused_title
                current.muted -> R.string.notification_muted_title
                else -> R.string.notification_title
            },
        )
        val text = warning ?: current.status
        val key = "$title|$text|${current.muted}"
        if (current.running && key != shownNotification) {
            shownNotification = key
            getSystemService(NotificationManager::class.java)
                .notify(NOTIFICATION_ID, buildNotification(title, text, current.muted))
        }
    }

    private fun setMuted(muted: Boolean) = command { stream?.setMuted(muted) }

    /** The page records with getUserMedia: free the microphone, and take it back afterwards. */
    private fun setHeld(active: Boolean) {
        main.removeCallbacks(releaseHold)
        if (stream == null) return
        if (active) {
            command { stream?.setHeld(true) }
            capture?.stop()
            main.postDelayed(releaseHold, MAX_HOLD_MS)
        } else {
            resumeCapture()
            command { stream?.setHeld(false) }
        }
    }

    private fun resumeCapture() {
        capture?.start()
    }

    private fun command(task: () -> Unit) = scheduler.post {
        task()
        publishState()
    }

    private fun stop(finalWarning: String?) {
        stopCapture(finalWarning)
        stopSelf()
    }

    private fun stopCapture(finalWarning: String?) {
        val active = stream ?: return
        val session = sessionId
        val device = deviceId
        main.removeCallbacks(tick)
        main.removeCallbacks(releaseHold)
        capture?.stop()
        if (session != null && device != null) {
            capture?.let { store.saveSampleEnd(session, device, it.nextSample, System.currentTimeMillis()) }
        }
        capture = null
        stream = null
        sessionId = null
        deviceId = null
        scheduler.post { if (active.current.running) active.stop() }
        getSystemService(ConnectivityManager::class.java).unregisterNetworkCallback(networkCallback)
        getSystemService(AudioManager::class.java).unregisterAudioRecordingCallback(recordingCallback)
        network = null
        releaseLocks()
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        shownNotification = ""
        MicHub.publish(MicHub.stateJson(false, "Capture arrêtée", finalWarning, false, null, 0.0, null, null))
        if (finalWarning != null) {
            getSystemService(NotificationManager::class.java).notify(
                FINAL_NOTIFICATION_ID,
                NotificationCompat.Builder(this, CHANNEL)
                    .setSmallIcon(R.drawable.ic_mic)
                    .setContentTitle(getString(R.string.notification_stopped_title))
                    .setContentText(finalWarning)
                    .setStyle(NotificationCompat.BigTextStyle().bigText(finalWarning))
                    .setContentIntent(openApp())
                    .setAutoCancel(true)
                    .build(),
            )
        }
        Log.i(TAG, "capture stopped")
    }

    override fun onDestroy() {
        stopCapture(null)
        executor.shutdown()
        super.onDestroy()
    }

    private fun acquireLocks() {
        wakeLock = getSystemService(PowerManager::class.java)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "dungeonbot:mic")
            .apply {
                setReferenceCounted(false)
                acquire(MAX_LOCK_MS)
            }
        @Suppress("DEPRECATION") // No replacement keeps Wi-Fi out of power save with the screen off.
        val wifi = getSystemService(WifiManager::class.java)
            .createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "dungeonbot:mic")
        wifiLock = wifi.apply {
            setReferenceCounted(false)
            acquire()
        }
    }

    private fun releaseLocks() {
        wakeLock?.takeIf { it.isHeld }?.release()
        wifiLock?.takeIf { it.isHeld }?.release()
        wakeLock = null
        wifiLock = null
    }

    private fun buildNotification(title: String, text: String, muted: Boolean): Notification {
        val muteLabel = getString(if (muted) R.string.action_unmute else R.string.action_mute)
        return NotificationCompat.Builder(this, CHANNEL)
            .setSmallIcon(R.drawable.ic_mic)
            .setContentTitle(title)
            .setContentText(text)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setSilent(true)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .setContentIntent(openApp())
            .addAction(0, muteLabel, serviceAction(ACTION_TOGGLE_MUTE, 1))
            .addAction(0, getString(R.string.action_stop), serviceAction(ACTION_STOP, 2))
            .build()
    }

    private fun openApp(): PendingIntent = PendingIntent.getActivity(
        this,
        0,
        Intent(this, LobbyActivity::class.java),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
    )

    private fun serviceAction(action: String, code: Int): PendingIntent = PendingIntent.getService(
        this,
        code,
        Intent(this, MicService::class.java).setAction(action),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
    )

    companion object {
        private const val TAG = "DungeonBotMic"
        private const val CHANNEL = "mic"
        private const val NOTIFICATION_ID = 1
        private const val FINAL_NOTIFICATION_ID = 2
        private const val ACTION_START = "start"
        private const val ACTION_STOP = "stop"
        private const val ACTION_MUTE = "mute"
        private const val ACTION_TOGGLE_MUTE = "toggle_mute"
        private const val ACTION_HOLD = "hold"
        private const val EXTRA_SESSION = "session"
        private const val EXTRA_DEVICE = "device"
        private const val EXTRA_MUTED = "muted"
        private const val EXTRA_ACTIVE = "active"
        private const val TICK_MS = 200L
        private const val LOG_EVERY_TICKS = 50 // 10 s
        private const val MAX_HOLD_MS = 5 * 60 * 1000L
        private const val MAX_LOCK_MS = 12 * 60 * 60 * 1000L

        /** Only while the app is visible: Android 14 forbids this from the background. */
        fun start(context: Context, sessionId: String, deviceId: String, muted: Boolean) {
            ContextCompat.startForegroundService(
                context,
                Intent(context, MicService::class.java)
                    .setAction(ACTION_START)
                    .putExtra(EXTRA_SESSION, sessionId)
                    .putExtra(EXTRA_DEVICE, deviceId)
                    .putExtra(EXTRA_MUTED, muted),
            )
        }

        fun stop(context: Context) = send(context, Intent().setAction(ACTION_STOP))

        fun setMuted(context: Context, muted: Boolean) =
            send(context, Intent().setAction(ACTION_MUTE).putExtra(EXTRA_MUTED, muted))

        fun setWebCapture(context: Context, active: Boolean) =
            send(context, Intent().setAction(ACTION_HOLD).putExtra(EXTRA_ACTIVE, active))

        private fun send(context: Context, intent: Intent) {
            if (MicHub.running) context.startService(intent.setClass(context, MicService::class.java))
        }
    }
}
