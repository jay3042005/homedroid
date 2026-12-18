package dev.homedroid

import android.content.Context
import org.json.JSONObject

/**
 * "Install updates as root": Homedroid's own updates ([Updater]) go through `pm install` as root
 * instead of Android's installer, so they never wait for a tap on the phone, whoever installed
 * the app first. The update is checked exactly as before (package, version, signing key and,
 * for automatic updates, SHA256SUMS); only the last step changes. Nothing on the phone is
 * changed while it is on, so turning it off has nothing to restore.
 */
object RootUpdates : RootFeature {
    override val id = "root-updates"

    override fun apply(ctx: Context, shell: RootShell, settings: JSONObject): RootCore.Outcome {
        val r = shell.run(RootUpdatesCore.PROBE, RootCore.COMMAND_TIMEOUT_MS)
        if (r.code == RootCore.TIMEOUT_CODE || r.code == RootCore.NO_SHELL_CODE) return r.outcome
        return if (RootUpdatesCore.pmFound(r.output)) RootCore.Outcome.OK else RootCore.Outcome.unsupported("pm not found")
    }

    override fun revert(ctx: Context, shell: RootShell, settings: JSONObject) = RootCore.Outcome.OK

    override fun status(ctx: Context, settings: JSONObject): JSONObject = JSONObject()
        .put("active", active(ctx))

    /** Whether the next update should go through pm: the feature is on and root is granted. */
    fun active(ctx: Context): Boolean = Config(ctx).rootFeatureEnabled(id) && Root.get(ctx).ready

    /** Installs [apk] as root; null on success (Android then restarts Homedroid), or why it failed. */
    fun install(ctx: Context, apk: java.io.File): String? {
        val r = Root.get(ctx).run(RootUpdatesCore.installScript(apk.path, ctx.packageName), RootUpdatesCore.INSTALL_TIMEOUT_MS)
        if (r.code == RootCore.NO_SHELL_CODE) return "Root isn't available"
        if (r.code == RootCore.TIMEOUT_CODE) return "pm install didn't finish in time"
        return RootUpdatesCore.installError(r.output)
    }
}
