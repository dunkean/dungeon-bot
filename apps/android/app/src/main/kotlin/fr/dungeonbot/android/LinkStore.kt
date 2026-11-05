package fr.dungeonbot.android

import android.content.Context
import fr.dungeonbot.protocol.TableLink

/** Private app storage. The link holds a secret: never log it, and backups are off in the manifest. */
class LinkStore(context: Context) {
    private val prefs = context.getSharedPreferences("dungeonbot", Context.MODE_PRIVATE)

    val link: TableLink?
        get() = prefs.getString(KEY_LINK, null)?.let(TableLink::parse)

    /** Last page of the lobby: reopening the entry link would go through the join screen again. */
    var lastUrl: String?
        get() = prefs.getString(KEY_LAST_URL, null)
        set(value) = prefs.edit().putString(KEY_LAST_URL, value).apply()

    var batteryPromptDone: Boolean
        get() = prefs.getBoolean(KEY_BATTERY, false)
        set(value) = prefs.edit().putBoolean(KEY_BATTERY, value).apply()

    fun save(link: TableLink) {
        prefs.edit().putString(KEY_LINK, link.url).remove(KEY_LAST_URL).apply()
    }

    fun clear() {
        prefs.edit().remove(KEY_LINK).remove(KEY_LAST_URL).apply()
    }

    /** Where capture of this device stopped, so that its sample index never goes backwards. */
    fun sampleEnd(sessionId: String, deviceId: String): Pair<Long, Long>? {
        val key = "$KEY_SAMPLES$sessionId:$deviceId"
        val end = prefs.getLong(key, -1)
        return if (end < 0) null else end to prefs.getLong("$key:at", 0)
    }

    fun saveSampleEnd(sessionId: String, deviceId: String, end: Long, atWallMs: Long) {
        val key = "$KEY_SAMPLES$sessionId:$deviceId"
        prefs.edit().putLong(key, end).putLong("$key:at", atWallMs).apply()
    }

    private companion object {
        const val KEY_LINK = "link"
        const val KEY_LAST_URL = "last_url"
        const val KEY_BATTERY = "battery_prompt_done"
        const val KEY_SAMPLES = "samples:"
    }
}
