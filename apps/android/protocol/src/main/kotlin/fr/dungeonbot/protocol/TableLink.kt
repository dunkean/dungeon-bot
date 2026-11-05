package fr.dungeonbot.protocol

import java.net.URI
import java.util.Locale

/** A table link accepted by the app. [origin] has no trailing slash and no default port. */
data class TableLink(val url: String, val origin: String) {
    companion object {
        private val PATHS = setOf("/t", "/a", "/j", "/join")

        /** Returns the link, or null when it is not an HTTPS table link with its secret. */
        fun parse(text: String): TableLink? {
            val uri = uriOf(text.trim()) ?: return null
            if (uri.scheme?.lowercase(Locale.ROOT) != "https") return null
            if (uri.rawUserInfo != null || uri.rawQuery != null) return null
            val path = uri.path.orEmpty().trimEnd('/')
            if (path !in PATHS || uri.rawFragment.isNullOrEmpty()) return null
            val origin = originOf(uri) ?: return null
            return TableLink("$origin$path#${uri.rawFragment}", origin)
        }

        /** Origin of any URL, for comparing a page with the stored origin. */
        fun originOf(url: String?): String? = url?.let(::uriOf)?.let(::originOf)

        fun isEntryPath(url: String): Boolean = uriOf(url)?.path.orEmpty().trimEnd('/') in PATHS

        private fun uriOf(text: String): URI? = try {
            URI(text)
        } catch (_: Exception) {
            null
        }

        private fun originOf(uri: URI): String? {
            val scheme = uri.scheme?.lowercase(Locale.ROOT) ?: return null
            val host = uri.host?.lowercase(Locale.ROOT) ?: return null
            val default = (scheme == "https" && uri.port == 443) || (scheme == "http" && uri.port == 80)
            return if (uri.port == -1 || default) "$scheme://$host" else "$scheme://$host:${uri.port}"
        }
    }
}
