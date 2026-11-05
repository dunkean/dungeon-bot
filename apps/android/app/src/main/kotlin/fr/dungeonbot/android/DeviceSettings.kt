package fr.dungeonbot.android

import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.content.ComponentName
import android.content.Intent
import android.content.pm.verify.domain.DomainVerificationManager
import android.content.pm.verify.domain.DomainVerificationUserState
import android.net.Uri
import android.os.Build
import android.os.PowerManager
import android.provider.Settings
import android.widget.Toast
import java.util.Locale

/** The screens Android and the Xiaomi skins require to keep a microphone alive with the screen off. */
object DeviceSettings {
    private val XIAOMI_BRANDS = setOf("xiaomi", "redmi", "poco")

    val isXiaomi: Boolean
        get() = Build.MANUFACTURER.lowercase(Locale.ROOT) in XIAOMI_BRANDS ||
            Build.BRAND.lowercase(Locale.ROOT) in XIAOMI_BRANDS

    fun isBatteryExempt(activity: Activity): Boolean =
        activity.getSystemService(PowerManager::class.java)
            .isIgnoringBatteryOptimizations(activity.packageName)

    @SuppressLint("BatteryLife") // Sideloaded app recording a session: this is the intended use.
    fun requestBatteryExemption(activity: Activity) {
        val intent = Intent(
            Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
            Uri.parse("package:${activity.packageName}"),
        )
        open(activity, listOf(intent))
    }

    /** Android 12+ opens the browser for a link it could not verify, until the user allows it here. */
    fun linksNeedApproval(activity: Activity): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) return false
        val host = Uri.parse(BuildConfig.TRUSTED_ORIGIN).host
        val state = activity.getSystemService(DomainVerificationManager::class.java)
            .getDomainVerificationUserState(activity.packageName)
            ?.hostToStateMap?.get(host)
        return state == DomainVerificationUserState.DOMAIN_STATE_NONE
    }

    fun openLinkSettings(activity: Activity) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) return
        val intent = Intent(
            Settings.ACTION_APP_OPEN_BY_DEFAULT_SETTINGS,
            Uri.parse("package:${activity.packageName}"),
        )
        open(activity, listOf(intent))
    }

    /** Asked once, after the first capture starts. */
    fun promptOnce(activity: Activity, store: LinkStore) {
        if (store.batteryPromptDone) return
        store.batteryPromptDone = true
        if (isXiaomi) return showXiaomi(activity)
        if (isBatteryExempt(activity)) return
        AlertDialog.Builder(activity)
            .setTitle(R.string.battery_title)
            .setMessage(R.string.battery_body)
            .setPositiveButton(R.string.action_allow) { _, _ -> requestBatteryExemption(activity) }
            .setNegativeButton(R.string.action_later, null)
            .show()
    }

    fun showXiaomi(activity: Activity) {
        val items = arrayOf(
            activity.getString(R.string.xiaomi_autostart),
            activity.getString(R.string.xiaomi_battery),
            activity.getString(R.string.xiaomi_recents),
        )
        AlertDialog.Builder(activity)
            .setTitle(R.string.xiaomi_title)
            .setItems(items) { _, which ->
                when (which) {
                    0 -> open(activity, listOf(autostartIntent()))
                    1 -> open(activity, listOf(batterySaverIntent(activity)))
                    else -> AlertDialog.Builder(activity)
                        .setMessage(R.string.xiaomi_recents_help)
                        .setPositiveButton(R.string.action_close, null)
                        .show()
                }
            }
            .setNegativeButton(R.string.action_close, null)
            .show()
    }

    private fun autostartIntent() = Intent().setComponent(
        ComponentName(
            "com.miui.securitycenter",
            "com.miui.permcenter.autostart.AutoStartManagementActivity",
        ),
    )

    private fun batterySaverIntent(activity: Activity) = Intent()
        .setComponent(
            ComponentName(
                "com.miui.powerkeeper",
                "com.miui.powerkeeper.ui.HiddenAppsConfigActivity",
            ),
        )
        .putExtra("package_name", activity.packageName)
        .putExtra("package_label", activity.getString(R.string.app_name))

    /** These screens are private to the skin and change between versions: fall back to app info. */
    private fun open(activity: Activity, intents: List<Intent>) {
        for (intent in intents) {
            try {
                activity.startActivity(intent)
                return
            } catch (_: Exception) {
                // ActivityNotFoundException, or SecurityException on a screen that is not exported.
            }
        }
        Toast.makeText(activity, R.string.xiaomi_fallback, Toast.LENGTH_LONG).show()
        activity.startActivity(
            Intent(
                Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                Uri.parse("package:${activity.packageName}"),
            ),
        )
    }
}
