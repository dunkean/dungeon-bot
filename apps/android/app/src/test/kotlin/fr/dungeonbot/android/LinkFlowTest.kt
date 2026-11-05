package fr.dungeonbot.android

import android.app.AlertDialog
import android.app.Application
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Intent
import android.net.Uri
import android.widget.EditText
import androidx.test.core.app.ApplicationProvider
import fr.dungeonbot.protocol.TableLink
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowDialog
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

/** Real Android framework code (Uri, Intent, IntentFilter) and the merged manifest of the app. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [34]) // SDK 35 needs a newer JDK than this build uses.
class LinkFlowTest {
    private val app = ApplicationProvider.getApplicationContext<Application>()
    private val store = LinkStore(app)
    private val link = "https://dungeonbot.example.org/t#tok-en_1"

    @Before
    fun clean() = store.clear()

    private fun view(data: String) = Intent(Intent.ACTION_VIEW, Uri.parse(data))
        .addCategory(Intent.CATEGORY_BROWSABLE)

    private fun resolves(data: String) = app.packageManager.queryIntentActivities(view(data), 0)
        .any { it.activityInfo.name == LinkActivity::class.java.name }

    private fun open(intent: Intent) =
        Robolectric.buildActivity(LinkActivity::class.java, intent.setClass(app, LinkActivity::class.java))
            .setup().get()

    private fun nextActivity() = shadowOf(app).nextStartedActivity

    private fun clipboard(text: String) = app.getSystemService(ClipboardManager::class.java)
        .setPrimaryClip(ClipData.newPlainText("lien", text))

    private fun lastDialog() = ShadowDialog.getLatestDialog() as AlertDialog?

    @Test
    fun theFragmentSurvivesUriIntentAndFilterMatching() {
        val intent = view(link)
        assertEquals(link, intent.dataString)
        assertEquals("tok-en_1", intent.data?.fragment)
        assertEquals("/t", intent.data?.path)
        assertTrue(resolves(link), "the filter matches on the path, whatever the fragment")
        assertEquals(link, TableLink.parse(intent.dataString!!)?.url)
    }

    @Test
    fun theManifestClaimsOnlyTheTablePathsOfTheTrustedHost() {
        listOf("/t#x", "/a#x", "/j#x").forEach {
            assertTrue(resolves("https://dungeonbot.example.org$it"), it)
        }
        assertTrue(resolves("dungeonbot://open?url=x"))
        listOf(
            "https://dungeonbot.example.org/",
            "https://dungeonbot.example.org/sessions/1",
            "https://dungeonbot.example.org/app/dungeonbot.apk",
            "https://evil.example/t#x",
            "http://dungeonbot.example.org/t#x",
            "dungeonbot://other",
        ).forEach { assertFalse(resolves(it), it) }
    }

    @Test
    fun anAppLinkOpensTheLobbyOnAFreshInstall() {
        open(view(link))
        assertEquals(link, store.link?.url)
        assertEquals(LobbyActivity::class.java.name, nextActivity()?.component?.className)
    }

    @Test
    fun theCustomSchemeOpensTheLobby() {
        open(view("dungeonbot://open?url=https%3A%2F%2Fdungeonbot.example.org%2Ft%23tok-en_1"))
        assertEquals(link, store.link?.url)
    }

    @Test
    fun aForeignDeepLinkStoresNothingUntilConfirmed() {
        val activity = open(view("dungeonbot://open?url=https%3A%2F%2Fevil.example%2Ft%23tok"))
        assertNull(store.link)
        assertNull(nextActivity())
        val dialog = assertNotNull(lastDialog())
        assertTrue(shadowOf(dialog).message.contains("evil.example"), "the host is shown")
        dialog.getButton(AlertDialog.BUTTON_NEGATIVE).performClick()
        shadowOf(activity.mainLooper).idle()
        assertNull(store.link)
    }

    @Test
    fun aTrustedDeepLinkDoesNotSilentlyReplaceAnotherSite() {
        store.save(TableLink.parse("https://lan.test/t#mine")!!)
        open(view(link))
        assertEquals("https://lan.test", store.link?.origin)
        val dialog = assertNotNull(lastDialog())
        dialog.getButton(AlertDialog.BUTTON_POSITIVE).performClick()
        shadowOf(android.os.Looper.getMainLooper()).idle()
        assertEquals(link, store.link?.url)
        val next = assertNotNull(nextActivity())
        assertTrue(next.flags and Intent.FLAG_ACTIVITY_CLEAR_TASK != 0, "a new origin needs a new WebView")
    }

    @Test
    fun theClipboardOpensTheLobbyWithoutATapOnceFocused() {
        clipboard(link)
        val activity = open(Intent())
        assertNull(store.link, "read only with the focus")
        activity.onWindowFocusChanged(true)
        assertEquals(link, store.link?.url)
        assertEquals(LobbyActivity::class.java.name, nextActivity()?.component?.className)
    }

    @Test
    fun aForeignClipboardOnlyFillsTheField() {
        clipboard("https://other.example/t#tok")
        val activity = open(Intent())
        activity.onWindowFocusChanged(true)
        assertNull(store.link)
        assertNull(nextActivity())
        assertEquals("https://other.example/t#tok", activity.findViewById<EditText>(R.id.link).text.toString())
    }

    @Test
    fun changingTheLinkByHandDoesNotBounceBackThroughTheClipboard() {
        clipboard(link)
        val activity = open(Intent().putExtra(LinkActivity.EXTRA_MANUAL, true))
        activity.onWindowFocusChanged(true)
        assertNull(store.link)
        assertNull(nextActivity())
    }

    @Test
    fun aPastedForeignLinkStillOpens() {
        val activity = open(Intent())
        activity.findViewById<EditText>(R.id.link).setText("https://other.example/t#tok")
        activity.findViewById<android.view.View>(R.id.open).performClick()
        assertEquals("https://other.example", store.link?.origin)
    }
}
