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
 * Kernels disagree on whether a control takes decimal microamps or hexadecimal microamps (and
 * MediaTek's `chg1_current` stores 0 when its parser rejects a write), so a write tries decimal
 * before hex until the working format is known, verifies the read-back, and puts the previous
 * value back before reporting a failure. The working format is saved in the state file.
 *
 * Charger and thermal drivers may set the limit again on their own (MediaTek's thermal policy does),
 * so while the feature is on a timer reads it back every [RootChargeCurrentCore.RECHECK_S] seconds
 * and writes it again if it changed.
 */
object RootChargeCurrent : RootFeature {
    override val id = "charge-current"
    override val disableOnApplyFailure = true

    @Volatile private var found: RootChargeCurrentCore.Found? = null
    @Volatile private var scannedAt = 0L
    @Volatile private var appliedMa: Int? = null
    private val lock = Any()
    private var timer: ScheduledExecutorService? = null

    override fun settings(posted: JSONObject, current: JSONObject): JSONObject = RootChargeCurrentCore.parseSettings(posted, current)

    private fun stateFile(ctx: Context) = File(ctx.filesDir, RootChargeCurrentCore.STATE_FILE)

    private fun storedPrevious(ctx: Context): RootChargeCurrentCore.Previous? =
        RootChargeCurrentCore.parsePrevious(stateFile(ctx).takeIf { it.isFile }?.readText() ?: "")

    /** A found control whose format was already confirmed by a write keeps that format. */
    private fun withStoredFormat(prev: RootChargeCurrentCore.Previous?, control: RootChargeCurrentCore.Found?): RootChargeCurrentCore.Found? {
        if (prev == null || control == null || !prev.detected || prev.path != control.path) return control
        return RootChargeCurrentCore.Found(control.path, prev.format, control.value)
    }

    private fun scan(ctx: Context, shell: RootShell): RootCore.Outcome? {
        val r = shell.run(RootChargeCurrentCore.detectScript(), RootCore.COMMAND_TIMEOUT_MS)
        if (r.code == RootCore.TIMEOUT_CODE || r.code == RootCore.NO_SHELL_CODE) return r.outcome
        found = withStoredFormat(storedPrevious(ctx), RootChargeCurrentCore.pick(RootChargeCurrentCore.parseDetect(r.output)))
        scannedAt = System.currentTimeMillis()
        return null
    }

    private class WriteResult(val format: RootChargeCurrentCore.Format?, val outcome: RootCore.Outcome?)

    /**
     * Writes [target] using the saved format when [learned], otherwise trying decimal then hex.
     * Returns the format that took, or an outcome after putting [restore] back if the write failed.
     */
    private fun write(
        run: (String) -> RootShell.Result,
        path: String,
        order: List<RootChargeCurrentCore.Format>,
        preferred: RootChargeCurrentCore.Format,
        target: Long,
        restore: Long?,
    ): WriteResult {
        val tried = ArrayList<Pair<RootChargeCurrentCore.Format, Long?>>(2)
        var last: Long? = null
        var failure: RootCore.Outcome? = null
        for (format in order) {
            val r = run(RootChargeCurrentCore.writeScript(path, format, target))
            if (r.code == RootCore.TIMEOUT_CODE || r.code == RootCore.NO_SHELL_CODE) return WriteResult(null, r.outcome)
            val back = RootChargeCurrentCore.parseSet(r.output)
            tried.add(format to back)
            last = back
            if (RootChargeCurrentCore.matches(format, back, target)) return WriteResult(format, null)
            failure = RootCore.Outcome.failed("The kernel did not keep the value (read back ${back ?: "nothing"})")
            if (!RootChargeCurrentCore.shouldTryNext(format, back, target)) break
        }
        var detail = failure?.detail ?: "The kernel did not keep the value (read back ${last ?: "nothing"})"
        if (restore != null && !RootChargeCurrentCore.sameValue(restore, last)) {
            var restored = false
            var restoreBack: Long? = last
            for (format in RootChargeCurrentCore.restoreOrder(preferred, tried, target)) {
                val r = run(RootChargeCurrentCore.writeScript(path, format, restore))
                if (r.code == RootCore.TIMEOUT_CODE || r.code == RootCore.NO_SHELL_CODE) break
                restoreBack = RootChargeCurrentCore.parseSet(r.output)
                if (RootChargeCurrentCore.sameValue(restore, restoreBack)) { restored = true; break }
            }
            detail += if (restored) "; restored the previous value"
            else "; could not restore the previous value (read back ${restoreBack ?: "nothing"})"
        }
        return WriteResult(null, RootCore.Outcome.failed(detail))
    }

    override fun apply(ctx: Context, shell: RootShell, settings: JSONObject): RootCore.Outcome {
        scan(ctx, shell)?.let { return it }
        val control = found ?: run {
            appliedMa = null
            return RootCore.Outcome.unsupported("No charge current control was found on this phone")
        }
        val ma = RootChargeCurrentCore.parseSettings(JSONObject(), settings).getInt("ma")
        val file = stateFile(ctx)
        val stored = RootChargeCurrentCore.parsePrevious(file.takeIf { it.isFile }?.readText() ?: "")
        // The first value seen is the one restored; a second apply never overwrites it.
        val prev = if (stored == null || stored.path != control.path) {
            val read = control.value ?: return RootCore.Outcome.failed("Could not read ${control.path}")
            RootChargeCurrentCore.Previous(control.path, control.format, RootChargeCurrentCore.restoreValue(read)).also { file.writeText(RootChargeCurrentCore.previousJson(it)) }
        } else {
            val value = RootChargeCurrentCore.restoreValue(stored.value)
            if (value == stored.value) stored else RootChargeCurrentCore.Previous(stored.path, stored.format, value, stored.detected).also { file.writeText(RootChargeCurrentCore.previousJson(it)) }
        }
        val preferred = if (prev.detected) prev.format else control.format
        val target = ma * 1000L
        val w = write(
            run = { shell.run(it, RootCore.COMMAND_TIMEOUT_MS) },
            path = control.path,
            order = RootChargeCurrentCore.writeOrder(preferred, prev.detected),
            preferred = preferred,
            target = target,
            restore = prev.value,
        )
        val working = w.format
        if (working == null) {
            appliedMa = null
            if (prev.detected) file.writeText(RootChargeCurrentCore.previousJson(RootChargeCurrentCore.Previous(prev.path, prev.format, prev.value, detected = false)))
            scan(ctx, shell)
            return w.outcome ?: RootCore.Outcome.failed("The kernel did not keep the value")
        }
        if (!prev.detected || prev.format != working) {
            file.writeText(RootChargeCurrentCore.previousJson(RootChargeCurrentCore.Previous(prev.path, working, prev.value, detected = true)))
        }
        appliedMa = ma
        scan(ctx, shell)
        startTimer(ctx.applicationContext)
        return RootCore.Outcome.OK
    }

    override fun revert(ctx: Context, shell: RootShell, settings: JSONObject): RootCore.Outcome {
        stopTimer()
        appliedMa = null
        val file = stateFile(ctx)
        val prev = RootChargeCurrentCore.parsePrevious(file.takeIf { it.isFile }?.readText() ?: "")
        if (prev == null) { file.delete(); return RootCore.Outcome.OK }
        val w = write(
            run = { shell.run(it, RootCore.COMMAND_TIMEOUT_MS) },
            path = prev.path,
            order = listOf(prev.format, RootChargeCurrentCore.other(prev.format)),
            preferred = prev.format,
            target = RootChargeCurrentCore.restoreValue(prev.value),
            restore = null,
        )
        if (w.format == null) return RootCore.Outcome.failed("Could not restore ${prev.path}: ${w.outcome?.detail ?: "the kernel did not keep the value"}")
        file.delete()
        scan(ctx, shell)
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
            val detected = RootChargeCurrentCore.parseDetect(r.output).firstOrNull { it.path == control.path } ?: return
            val prev = storedPrevious(ctx)?.takeIf { it.path == detected.path }
            val learned = prev != null && prev.detected
            val now = if (learned) RootChargeCurrentCore.Found(detected.path, prev!!.format, detected.value) else detected
            found = now; scannedAt = System.currentTimeMillis()
            val target = ma * 1000L
            if (RootChargeCurrentCore.matches(now.format, now.value, target)) return
            val saved = RootChargeCurrentCore.restoreValue(prev?.value ?: now.value)
            val w = write(
                run = { root.run(it) },
                path = now.path,
                order = RootChargeCurrentCore.writeOrder(now.format, learned),
                preferred = now.format,
                target = target,
                restore = saved,
            )
            if (w.format == null) {
                appliedMa = null
                if (prev != null && prev.detected) stateFile(ctx).writeText(RootChargeCurrentCore.previousJson(RootChargeCurrentCore.Previous(prev.path, prev.format, prev.value, detected = false)))
                if (w.outcome?.code == "failed") {
                    stopTimer()
                    Config(ctx).setRootFeatureEnabled(id, false)
                    Jobs.line("Charge current limit: could not set $ma mA again (${w.outcome?.detail ?: "unknown error"}); turned the feature off")
                } else {
                    Jobs.line("Charge current limit: could not set $ma mA again (${w.outcome?.detail ?: "unknown error"})")
                }
                return
            }
            if (prev == null || !prev.detected || prev.format != w.format || prev.value != saved) {
                stateFile(ctx).writeText(RootChargeCurrentCore.previousJson(RootChargeCurrentCore.Previous(now.path, w.format, saved, detected = true)))
            }
            found = RootChargeCurrentCore.Found(now.path, w.format, target)
            Jobs.line("Charge current limit: set $ma mA again (something had changed it)")
        } catch (e: Exception) {
            Jobs.line("Charge current limit: ${e.message ?: e.javaClass.simpleName}")
        }
    }

    override fun status(ctx: Context, settings: JSONObject): JSONObject = RootChargeCurrentCore.statusJson(found, scannedAt, appliedMa)

    override fun action(ctx: Context, shell: RootShell, settings: JSONObject, action: String, body: JSONObject): RootCore.Outcome? = when (action) {
        "scan" -> scan(ctx, shell) ?: if (found == null) RootCore.Outcome.unsupported("No charge current control was found on this phone") else RootCore.Outcome.OK
        else -> null
    }
}
