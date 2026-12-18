package dev.homedroid

import android.content.Context
import org.json.JSONObject
import java.io.File
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit

/**
 * "Charge current limit": caps the current the charger puts into the battery, so a phone that stays
 * plugged in charges gently and runs cooler. The control file is found by what exists on the phone
 * ([RootChargeCurrentCore.CONTROLS]), not by its model name. The value found before the first change
 * is kept in [RootChargeCurrentCore.STATE_FILE] so [revert] restores it.
 *
 * Charger and thermal drivers may set the limit again on their own (MediaTek's thermal policy does),
 * so while the feature is on a timer reads it back every [RootChargeCurrentCore.RECHECK_S] seconds
 * and writes it again if it changed.
 */
object RootChargeCurrent : RootFeature {
    override val id = "charge-current"

    @Volatile private var found: RootChargeCurrentCore.Found? = null
    @Volatile private var scannedAt = 0L
    @Volatile private var appliedMa: Int? = null
    private val lock = Any()
    private var timer: ScheduledExecutorService? = null

    override fun settings(posted: JSONObject, current: JSONObject): JSONObject = RootChargeCurrentCore.parseSettings(posted, current)

    private fun stateFile(ctx: Context) = File(ctx.filesDir, RootChargeCurrentCore.STATE_FILE)

    private fun scan(shell: RootShell): RootCore.Outcome? {
        val r = shell.run(RootChargeCurrentCore.detectScript(), RootCore.COMMAND_TIMEOUT_MS)
        if (r.code == RootCore.TIMEOUT_CODE || r.code == RootCore.NO_SHELL_CODE) return r.outcome
        found = RootChargeCurrentCore.pick(RootChargeCurrentCore.parseDetect(r.output)); scannedAt = System.currentTimeMillis()
        return null
    }

    /** Writes [microamps] to [control] and reads it back; null when it took. */
    private fun write(shell: RootShell, path: String, format: RootChargeCurrentCore.Format, microamps: Long): RootCore.Outcome? {
        val r = shell.run(RootChargeCurrentCore.writeScript(path, format, microamps), RootCore.COMMAND_TIMEOUT_MS)
        if (r.code == RootCore.TIMEOUT_CODE || r.code == RootCore.NO_SHELL_CODE) return r.outcome
        val back = RootChargeCurrentCore.parseSet(r.output)
        if (!RootChargeCurrentCore.matches(format, back, microamps)) return RootCore.Outcome.failed("The kernel did not keep the value (read back ${back ?: "nothing"})")
        return null
    }

    override fun apply(ctx: Context, shell: RootShell, settings: JSONObject): RootCore.Outcome {
        scan(shell)?.let { return it }
        val control = found ?: run {
            appliedMa = null
            return RootCore.Outcome.unsupported("No charge current control was found on this phone")
        }
        val ma = RootChargeCurrentCore.parseSettings(JSONObject(), settings).getInt("ma")
        val file = stateFile(ctx)
        val prev = RootChargeCurrentCore.parsePrevious(file.takeIf { it.isFile }?.readText() ?: "")
        // The first value seen is the one restored; a second apply never overwrites it.
        if (prev == null || prev.path != control.path) {
            val value = control.value ?: return RootCore.Outcome.failed("Could not read ${control.path}")
            file.writeText(RootChargeCurrentCore.previousJson(RootChargeCurrentCore.Previous(control.path, control.format, value)))
        }
        write(shell, control.path, control.format, ma * 1000L)?.let { return it }
        appliedMa = ma
        scan(shell)
        startTimer(ctx.applicationContext)
        return RootCore.Outcome.OK
    }

    override fun revert(ctx: Context, shell: RootShell, settings: JSONObject): RootCore.Outcome {
        stopTimer()
        appliedMa = null
        val file = stateFile(ctx)
        val prev = RootChargeCurrentCore.parsePrevious(file.takeIf { it.isFile }?.readText() ?: "")
        if (prev == null) { file.delete(); return RootCore.Outcome.OK }
        write(shell, prev.path, prev.format, prev.value)?.let { return RootCore.Outcome.failed("Could not restore ${prev.path}: ${it.detail}") }
        file.delete()
        scan(shell)
        return RootCore.Outcome.OK
    }

    private fun startTimer(app: Context) = synchronized(lock) {
        if (timer != null) return@synchronized
        val s = RootChargeCurrentCore.RECHECK_S
        timer = Executors.newSingleThreadScheduledExecutor { r -> Thread(r, "root-charge-current").apply { isDaemon = true } }.also {
            it.scheduleWithFixedDelay({ tick(app) }, s, s, TimeUnit.SECONDS)
        }
    }

    private fun stopTimer() = synchronized(lock) { timer?.shutdownNow(); timer = null }

    /** Reads the limit back and writes it again when a driver replaced it. */
    private fun tick(ctx: Context) {
        try {
            val root = Root.get(ctx)
            if (!root.ready || !Config(ctx).rootFeatureEnabled(id)) return
            val control = found ?: return
            val ma = RootChargeCurrentCore.parseSettings(JSONObject(), root.settingsOf(id)).getInt("ma")
            val r = root.run(RootChargeCurrentCore.detectScript())
            if (!r.ok && r.output.isEmpty()) return
            val now = RootChargeCurrentCore.parseDetect(r.output).firstOrNull { it.path == control.path } ?: return
            found = now; scannedAt = System.currentTimeMillis()
            if (RootChargeCurrentCore.matches(now.format, now.value, ma * 1000L)) return
            val w = root.run(RootChargeCurrentCore.writeScript(now.path, now.format, ma * 1000L))
            val back = RootChargeCurrentCore.parseSet(w.output)
            Jobs.line(if (RootChargeCurrentCore.matches(now.format, back, ma * 1000L)) "Charge current limit: set $ma mA again (something had changed it)"
                else "Charge current limit: could not set $ma mA again")
        } catch (e: Exception) {
            Jobs.line("Charge current limit: ${e.message ?: e.javaClass.simpleName}")
        }
    }

    override fun status(ctx: Context, settings: JSONObject): JSONObject = RootChargeCurrentCore.statusJson(found, scannedAt, appliedMa)

    override fun action(ctx: Context, shell: RootShell, settings: JSONObject, action: String, body: JSONObject): RootCore.Outcome? = when (action) {
        "scan" -> scan(shell) ?: if (found == null) RootCore.Outcome.unsupported("No charge current control was found on this phone") else RootCore.Outcome.OK
        else -> null
    }
}
