package fr.dungeonbot.android

import android.app.Activity
import android.app.AlertDialog
import android.content.ClipboardManager
import android.content.Intent
import android.os.Bundle
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import fr.dungeonbot.protocol.DeepLink
import fr.dungeonbot.protocol.DeepLinkAction
import fr.dungeonbot.protocol.TableLink

/**
 * Entry point: the table link gives the app its site, so no URL is built into the APK. It comes from
 * a tap on the link (App Link or custom scheme), from the clipboard, or by hand.
 */
class LinkActivity : Activity() {
    private lateinit var store: LinkStore
    private lateinit var field: EditText
    private lateinit var message: TextView
    private val manual: Boolean get() = intent.getBooleanExtra(EXTRA_MANUAL, false)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        store = LinkStore(this)
        val stored = store.link
        when (val action = DeepLink.decide(intent.dataString, BuildConfig.TRUSTED_ORIGIN, stored, MicHub.running)) {
            is DeepLinkAction.Open -> adopt(action.link)
            is DeepLinkAction.Confirm -> confirm(action.link, stored)
            DeepLinkAction.Resume, DeepLinkAction.Ignore -> continueNormally()
        }
    }

    private fun continueNormally() {
        if (store.link != null) {
            startActivity(Intent(this, LobbyActivity::class.java))
            finish()
        } else {
            showLinkScreen()
        }
    }

    /** A website can fire this, so the dialog must say where the link leads. */
    private fun confirm(link: TableLink, stored: TableLink?) {
        val sameSite = stored?.origin == link.origin && link.origin == BuildConfig.TRUSTED_ORIGIN
        val text = if (sameSite) {
            getString(R.string.deep_link_confirm_mic)
        } else {
            getString(R.string.deep_link_confirm_origin, link.origin)
        }
        AlertDialog.Builder(this)
            .setMessage(text)
            .setCancelable(false)
            .setPositiveButton(R.string.action_yes) { _, _ -> adopt(link) }
            .setNegativeButton(R.string.action_cancel) { _, _ -> continueNormally() }
            .show()
    }

    /** The stored origin gates the bridge, and every path that changes it comes through here. */
    private fun adopt(link: TableLink) {
        val newOrigin = store.link?.origin != link.origin
        MicService.stop(this)
        store.save(link)
        val lobby = Intent(this, LobbyActivity::class.java).putExtra(LobbyActivity.EXTRA_RELOAD, true)
        // The WebView is locked to one origin from its creation, so another origin needs a new one.
        if (newOrigin) lobby.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK)
        startActivity(lobby)
        finish()
    }

    private fun showLinkScreen() {
        WindowCompat.setDecorFitsSystemWindows(window, false)
        setContentView(R.layout.activity_link)
        val root = findViewById<View>(R.id.root)
        ViewCompat.setOnApplyWindowInsetsListener(root) { view, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime(),
            )
            view.setPadding(view.paddingLeft, bars.top, view.paddingRight, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }
        field = findViewById(R.id.link)
        message = findViewById(R.id.message)
        findViewById<Button>(R.id.paste).setOnClickListener { paste() }
        findViewById<Button>(R.id.open).setOnClickListener { submit() }
    }

    /** Android only gives the clipboard to the app with the focus, so resume is too early. */
    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (!hasFocus || isFinishing || !::field.isInitialized || field.text.isNotEmpty()) return
        val text = clipboardText() ?: return
        val trusted = DeepLink.fromClipboard(text, BuildConfig.TRUSTED_ORIGIN)
        if (trusted != null && !manual) return adopt(trusted)
        if (TableLink.parse(text) != null) {
            field.setText(text.trim())
            show(getString(R.string.link_detected))
        }
    }

    private fun paste() {
        val text = clipboardText()
        if (text == null) show(getString(R.string.link_empty_clipboard)) else field.setText(text.trim())
    }

    private fun submit() {
        val link = TableLink.parse(field.text.toString())
        if (link == null) return show(getString(R.string.link_invalid))
        adopt(link)
    }

    private fun clipboardText(): String? {
        val clipboard = getSystemService(ClipboardManager::class.java)
        val item = clipboard.primaryClip?.takeIf { it.itemCount > 0 }?.getItemAt(0)
        return item?.coerceToText(this)?.toString()?.takeIf { it.isNotBlank() }
    }

    private fun show(text: String) {
        message.text = text
        message.visibility = View.VISIBLE
    }

    companion object {
        /** The user asked to change the link: the clipboard must not send them straight back. */
        const val EXTRA_MANUAL = "manual"
    }
}
