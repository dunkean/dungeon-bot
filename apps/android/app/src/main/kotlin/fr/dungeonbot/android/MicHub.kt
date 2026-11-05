package fr.dungeonbot.android

import android.os.Handler
import android.os.Looper
import org.json.JSONObject

/** Latest native state, handed to whichever page is open. The service never waits for a page. */
object MicHub {
    private val main = Handler(Looper.getMainLooper())

    @Volatile
    var state: String = idleState()
        private set

    @Volatile
    var running = false
        private set

    /** Called on the main thread. */
    @Volatile
    var listener: ((String) -> Unit)? = null

    fun publish(json: JSONObject) {
        val text = json.toString()
        running = json.optBoolean("running")
        state = text
        main.post { listener?.invoke(text) }
    }

    fun idleState(status: String = "Microphone arrêté", warning: String? = null): String =
        stateJson(false, status, warning, false, null, 0.0, null, null).toString()

    fun stateJson(
        running: Boolean,
        status: String,
        warning: String?,
        muted: Boolean,
        mode: String?,
        level: Double,
        sessionId: String?,
        deviceId: String?,
    ): JSONObject = JSONObject()
        .put("running", running)
        .put("status", status)
        .put("warning", warning ?: JSONObject.NULL)
        .put("muted", muted)
        .put("mode", mode ?: JSONObject.NULL)
        .put("level", level)
        .put("sessionId", sessionId ?: JSONObject.NULL)
        .put("deviceId", deviceId ?: JSONObject.NULL)
}
