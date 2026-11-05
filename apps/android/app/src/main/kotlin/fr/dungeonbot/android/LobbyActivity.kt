package fr.dungeonbot.android

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.net.http.SslError
import android.os.Build
import android.os.Bundle
import android.view.Gravity
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.PermissionRequest
import android.webkit.SslErrorHandler
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.ImageButton
import android.widget.Toast
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.webkit.JavaScriptReplyProxy
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import fr.dungeonbot.protocol.TableLink
import org.json.JSONObject

/**
 * The site in a WebView, locked to the origin of the stored link: only that origin gets the bridge
 * and the microphone, and any other navigation leaves for the external browser.
 */
class LobbyActivity : Activity() {
    private lateinit var store: LinkStore
    private lateinit var web: WebView
    private lateinit var origin: String
    private var reply: JavaScriptReplyProxy? = null
    private var visible = false
    private var muted = false
    private var pendingStart: Pair<String, String>? = null
    private var pendingGrant: PermissionRequest? = null
    private var fileCallback: ValueCallback<Array<Uri>>? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        store = LinkStore(this)
        val link = store.link ?: return toLinkScreen()
        origin = link.origin
        WindowCompat.setDecorFitsSystemWindows(window, false)
        web = createWebView()
        val root = FrameLayout(this)
        root.addView(web, ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
        root.addView(menuButton(), FrameLayout.LayoutParams(dp(30), dp(30), Gravity.TOP or Gravity.END))
        setContentView(root)
        // targetSdk 35 draws behind the system bars and the keyboard: keep the chat field visible.
        ViewCompat.setOnApplyWindowInsetsListener(root) { view, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout() or
                    WindowInsetsCompat.Type.ime(),
            )
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }
        installBridge()
        web.loadUrl(entryUrl(link))
    }

    /** A tap on another table link of this site, while the lobby is open. */
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (!intent.getBooleanExtra(EXTRA_RELOAD, false) || !::web.isInitialized) return
        store.link?.takeIf { it.origin == origin }?.let { web.loadUrl(entryUrl(it)) }
    }

    /** The lobby page when a login survives, otherwise the link, which signs in again. */
    private fun entryUrl(link: TableLink): String {
        val last = store.lastUrl
        val cookies = CookieManager.getInstance().getCookie(origin)
        return if (last != null && cookies != null && TableLink.originOf(last) == origin) last else link.url
    }

    @SuppressLint("SetJavaScriptEnabled") // The site is the whole app; the origin lock below scopes it.
    private fun createWebView(): WebView = WebView(this).apply {
        setBackgroundColor(Color.parseColor("#15110d"))
        settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            mediaPlaybackRequiresUserGesture = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            allowFileAccess = false
            allowContentAccess = false
            setSupportMultipleWindows(false)
            userAgentString = "$userAgentString DungeonBotApp/${BuildConfig.VERSION_NAME}"
        }
        CookieManager.getInstance().setAcceptCookie(true)
        webViewClient = LobbyClient()
        webChromeClient = LobbyChrome()
    }

    private fun installBridge() {
        val ready = WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER) &&
            WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)
        if (!ready) {
            // Without these an origin check is impossible, so the page falls back to browser capture.
            Toast.makeText(this, R.string.bridge_missing, Toast.LENGTH_LONG).show()
            return
        }
        val rules = setOf(origin)
        WebViewCompat.addWebMessageListener(web, PORT, rules) { _, message, sourceOrigin, isMainFrame, proxy ->
            if (isMainFrame && sourceOrigin.toString().trimEnd('/') == origin) {
                reply = proxy
                onBridge(message)
            }
        }
        val script = assets.open("bridge.js").bufferedReader().use { it.readText() }
        WebViewCompat.addDocumentStartJavaScript(web, script, rules)
    }

    private fun onBridge(message: WebMessageCompat) {
        val command = try {
            JSONObject(message.data ?: return)
        } catch (_: Exception) {
            return
        }
        when (command.optString("cmd")) {
            "hello" -> push(MicHub.state)
            "startMic" -> startMic(command.optString("sessionId"), command.optString("deviceId"))
            "stopMic" -> MicService.stop(this)
            "setMuted" -> {
                muted = command.optBoolean("muted")
                MicService.setMuted(this, muted)
            }
            "webCapture" -> MicService.setWebCapture(this, command.optBoolean("active"))
        }
    }

    private fun startMic(sessionId: String, deviceId: String) {
        if (sessionId.isEmpty() || deviceId.isEmpty()) return
        if (!visible) {
            return push(MicHub.idleState("Capture arrêtée", getString(R.string.mic_needs_visible)))
        }
        if (!hasMicPermission()) {
            pendingStart = sessionId to deviceId
            return askPermissions()
        }
        MicService.start(this, sessionId, deviceId, muted)
        DeviceSettings.promptOnce(this, store)
    }

    private fun hasMicPermission() =
        checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    private fun askPermissions() {
        val wanted = mutableListOf(Manifest.permission.RECORD_AUDIO)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            wanted += Manifest.permission.POST_NOTIFICATIONS
        }
        requestPermissions(wanted.toTypedArray(), REQUEST_PERMISSIONS)
    }

    override fun onRequestPermissionsResult(code: Int, names: Array<String>, results: IntArray) {
        super.onRequestPermissionsResult(code, names, results)
        if (code != REQUEST_PERMISSIONS) return
        val granted = hasMicPermission()
        pendingGrant?.let {
            if (granted) it.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE)) else it.deny()
        }
        pendingGrant = null
        val start = pendingStart
        pendingStart = null
        if (granted) {
            start?.let { (session, device) -> startMic(session, device) }
        } else if (start != null) {
            push(MicHub.idleState("Microphone perdu", getString(R.string.mic_permission_denied)))
        }
    }

    private fun push(state: String) {
        reply?.postMessage(state)
    }

    override fun onStart() {
        super.onStart()
        if (!::web.isInitialized) return
        visible = true
        MicHub.listener = ::push
        push(MicHub.state)
    }

    override fun onStop() {
        visible = false
        MicHub.listener = null
        if (::web.isInitialized) CookieManager.getInstance().flush()
        super.onStop()
    }

    override fun onDestroy() {
        if (::web.isInitialized) web.destroy()
        super.onDestroy()
    }

    @Deprecated("Activity keeps this for the back key without androidx.activity")
    override fun onBackPressed() {
        // finish() would leave the service alive with no way back but the notification.
        if (web.canGoBack()) web.goBack() else moveTaskToBack(true)
    }

    private fun menuButton() = ImageButton(this).apply {
        setImageResource(R.drawable.ic_more)
        setBackgroundColor(Color.parseColor("#66000000"))
        contentDescription = getString(R.string.menu_button)
        setOnClickListener { showMenu() }
    }

    private fun showMenu() {
        val actions = mutableListOf<Pair<Int, () -> Unit>>(
            R.string.menu_reload to { web.loadUrl(store.link?.url ?: origin) },
            R.string.menu_change_link to ::confirmChangeLink,
        )
        if (DeviceSettings.isXiaomi) {
            actions += R.string.menu_xiaomi to { DeviceSettings.showXiaomi(this) }
        }
        if (!DeviceSettings.isBatteryExempt(this)) {
            actions += R.string.menu_battery to { DeviceSettings.requestBatteryExemption(this) }
        }
        if (DeviceSettings.linksNeedApproval(this)) {
            actions += R.string.menu_open_links to { DeviceSettings.openLinkSettings(this) }
        }
        AlertDialog.Builder(this)
            .setTitle(R.string.menu_title)
            .setItems(actions.map { getString(it.first) }.toTypedArray()) { _, which ->
                actions[which].second()
            }
            .setNegativeButton(R.string.action_close, null)
            .show()
    }

    private fun confirmChangeLink() {
        AlertDialog.Builder(this)
            .setMessage(R.string.confirm_change_link)
            .setPositiveButton(R.string.action_yes) { _, _ ->
                MicService.stop(this)
                store.clear()
                startActivity(Intent(this, LinkActivity::class.java).putExtra(LinkActivity.EXTRA_MANUAL, true))
                finish()
            }
            .setNegativeButton(R.string.action_cancel, null)
            .show()
    }

    private fun toLinkScreen() {
        startActivity(Intent(this, LinkActivity::class.java))
        finish()
    }

    private fun dp(value: Int) = (value * resources.displayMetrics.density).toInt()

    private fun openExternally(uri: Uri) {
        if (uri.scheme !in setOf("https", "http", "mailto")) return
        try {
            startActivity(Intent(Intent.ACTION_VIEW, uri).addCategory(Intent.CATEGORY_BROWSABLE))
        } catch (_: Exception) {
            // Nothing can open it; staying on the page is the safe outcome.
        }
    }

    private inner class LobbyClient : WebViewClient() {
        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
            if (TableLink.originOf(request.url.toString()) == origin) return false
            if (request.isForMainFrame) openExternally(request.url)
            return true
        }

        override fun doUpdateVisitedHistory(view: WebView, url: String, isReload: Boolean) {
            if (TableLink.originOf(url) == origin && !TableLink.isEntryPath(url)) store.lastUrl = url
        }

        /** The site has a public certificate: an error is never something to click through. */
        @SuppressLint("WebViewClientOnReceivedSslError")
        override fun onReceivedSslError(view: WebView, handler: SslErrorHandler, error: SslError) {
            handler.cancel()
        }
    }

    private inner class LobbyChrome : WebChromeClient() {
        override fun onPermissionRequest(request: PermissionRequest) {
            val audioOnly = request.resources.contentEquals(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
            if (!audioOnly || TableLink.originOf(request.origin.toString()) != origin) return request.deny()
            if (hasMicPermission()) return request.grant(request.resources)
            pendingGrant = request
            askPermissions()
        }

        override fun onShowFileChooser(
            view: WebView,
            callback: ValueCallback<Array<Uri>>,
            params: FileChooserParams,
        ): Boolean {
            fileCallback?.onReceiveValue(null)
            fileCallback = callback
            return try {
                startActivityForResult(params.createIntent(), REQUEST_FILE)
                true
            } catch (_: Exception) {
                fileCallback = null
                false
            }
        }
    }

    @Deprecated("Activity has no result API without androidx.activity")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != REQUEST_FILE) return
        fileCallback?.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(resultCode, data))
        fileCallback = null
    }

    companion object {
        /** Only sent by LinkActivity: this activity is not exported. */
        const val EXTRA_RELOAD = "reload"
        private const val PORT = "DungeonBotAndroidPort"
        private const val REQUEST_PERMISSIONS = 1
        private const val REQUEST_FILE = 2
    }
}
