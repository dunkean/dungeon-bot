package fr.dungeonbot.protocol

import java.net.URI
import java.net.URLDecoder
import java.util.Locale

sealed interface DeepLinkAction {
    /** Not a table link: carry on as if the app had been opened normally. */
    data object Ignore : DeepLinkAction

    /** The table already open: nothing to change. */
    data object Resume : DeepLinkAction

    data class Open(val link: TableLink) : DeepLinkAction

    /** Only after the user has seen where it leads. */
    data class Confirm(val link: TableLink) : DeepLinkAction
}

/**
 * Any website can fire a deep link, so unlike a pasted link it proves nothing about what the user
 * wants. It may open a table on [trustedOrigin] without asking, and nothing else: the stored origin
 * decides who gets the microphone bridge, so it never changes silently.
 */
object DeepLink {
    private const val SCHEME = "dungeonbot"
    private const val HOST = "open"
    private val QUERY = Regex("url=([^&]*)")

    /** Reads an App Link, or `dungeonbot://open?url=<encoded link>` as the join page writes it. */
    fun linkOf(data: String?): TableLink? {
        if (data == null) return null
        val scheme = data.substringBefore(':', "").lowercase(Locale.ROOT)
        return if (scheme == SCHEME) customSchemeLink(data) else TableLink.parse(data)
    }

    fun decide(
        data: String?,
        trustedOrigin: String,
        stored: TableLink?,
        micActive: Boolean,
    ): DeepLinkAction {
        val link = linkOf(data) ?: return DeepLinkAction.Ignore
        return when {
            link.origin != trustedOrigin -> DeepLinkAction.Confirm(link)
            stored != null && stored.origin != trustedOrigin -> DeepLinkAction.Confirm(link)
            stored?.url == link.url -> DeepLinkAction.Resume
            micActive -> DeepLinkAction.Confirm(link)
            else -> DeepLinkAction.Open(link)
        }
    }

    /**
     * The first launch after an install has no deep link to go on, so the join page leaves the link
     * in the clipboard. Any app or website can write there too: same rule as a deep link, and a link
     * to another site only fills the field.
     */
    fun fromClipboard(text: String?, trustedOrigin: String): TableLink? =
        text?.let(TableLink::parse)?.takeIf { it.origin == trustedOrigin }

    private fun customSchemeLink(data: String): TableLink? {
        val uri = try {
            URI(data)
        } catch (_: Exception) {
            return null
        }
        val plain = uri.host?.lowercase(Locale.ROOT) == HOST && uri.port == -1 &&
            uri.rawUserInfo == null && uri.rawPath.isNullOrEmpty() && uri.rawFragment == null
        if (!plain) return null
        val encoded = QUERY.matchEntire(uri.rawQuery.orEmpty())?.groupValues?.get(1) ?: return null
        return try {
            TableLink.parse(URLDecoder.decode(encoded, "UTF-8"))
        } catch (_: IllegalArgumentException) {
            null
        }
    }
}
