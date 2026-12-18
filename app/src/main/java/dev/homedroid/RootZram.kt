package dev.homedroid

import android.content.Context
import org.json.JSONObject
import java.io.File

/**
 * "zram": sets the size and compression of Android's compressed RAM swap and `vm.swappiness`, so
 * more modules fit in memory before Android starts killing apps. The logic and scripts are in
 * [RootZramCore]. zram0 as it was before the first change is kept in [RootZramCore.STATE_FILE] and
 * put back by [revert]. Android sets zram up again at boot; [Root] applies this again when the
 * server starts.
 */
object RootZram : RootFeature {
    override val id = "zram"

    @Volatile private var scan: RootZramCore.Scan? = null
    @Volatile private var scannedAt = 0L

    override fun settings(posted: JSONObject, current: JSONObject): JSONObject = RootZramCore.parse(posted, current)

    private fun stateFile(ctx: Context) = File(ctx.filesDir, RootZramCore.STATE_FILE)

    /** Reads zram0; the outcome when the shell couldn't run. */
    private fun rescan(shell: RootShell): RootCore.Outcome? {
        val r = shell.run(RootZramCore.scanScript(), RootCore.COMMAND_TIMEOUT_MS)
        if (r.code == RootCore.TIMEOUT_CODE || r.code == RootCore.NO_SHELL_CODE) return r.outcome
        scan = RootZramCore.parseScan(r.output); scannedAt = System.currentTimeMillis()
        return null
    }

    private fun tooFull(s: RootZramCore.Scan) = RootCore.Outcome.failed(
        "Not enough free RAM to empty zram first (${(s.zram?.usedKb ?: 0) / 1024} MB in zram, ${(s.memAvailableKb ?: 0) / 1024} MB free); try again when less is running")

    private fun resize(shell: RootShell, disksize: Long, algorithm: String?, swapOn: Boolean): RootCore.Outcome? {
        val r = shell.run(RootZramCore.resizeScript(disksize, algorithm, swapOn), RootZramCore.RESIZE_TIMEOUT_MS)
        return if (RootZramCore.done(r.output)) null else r.outcome.takeIf { !it.ok } ?: RootCore.Outcome.failed("zram was not set up")
    }

    private fun setSwappiness(shell: RootShell, value: Int): RootCore.Outcome? {
        val r = shell.run(RootZramCore.swappinessScript(value), RootCore.COMMAND_TIMEOUT_MS)
        if (r.code == RootCore.TIMEOUT_CODE || r.code == RootCore.NO_SHELL_CODE) return r.outcome
        val back = RootZramCore.parseScan(r.output).swappiness
        return if (back == value) null else RootCore.Outcome.failed("The kernel did not take swappiness $value (it is ${back ?: "unknown"}; older kernels allow 0 to 100)")
    }

    override fun apply(ctx: Context, shell: RootShell, settings: JSONObject): RootCore.Outcome {
        rescan(shell)?.let { return it }
        val now = scan ?: return RootCore.Outcome.failed("Could not read zram")
        if (!now.present) return RootCore.Outcome.unsupported("This phone has no zram device")
        val s = RootZramCore.lenient(settings)
        val plan = try { RootZramCore.plan(now, s) } catch (e: RootCore.Invalid) { return RootCore.Outcome.failed(e.message ?: "Unknown compression algorithm") }
        // The first state seen is the one restored; a second apply never overwrites it.
        val file = stateFile(ctx)
        if (RootZramCore.parsePrevious(file.takeIf { it.isFile }?.readText() ?: "") == null) file.writeText(RootZramCore.previousOf(now).json())
        if (plan.resize) {
            if (!RootZramCore.fitsInRam(now)) return tooFull(now)
            val size = plan.disksize ?: now.disksize
            Jobs.line("zram: setting ${size / RootZramCore.MIB} MB${(plan.algorithm ?: now.algorithm)?.let { " with $it" } ?: ""}")
            resize(shell, size, plan.algorithm ?: now.algorithm, true)?.let { rescan(shell); return it }
        }
        if (s.swappiness >= 0 && s.swappiness != now.swappiness) setSwappiness(shell, s.swappiness)?.let { rescan(shell); return it }
        rescan(shell)
        return RootCore.Outcome.OK
    }

    override fun revert(ctx: Context, shell: RootShell, settings: JSONObject): RootCore.Outcome {
        val file = stateFile(ctx)
        val prev = RootZramCore.parsePrevious(file.takeIf { it.isFile }?.readText() ?: "") ?: run { file.delete(); return RootCore.Outcome.OK }
        rescan(shell)?.let { return it }
        val now = scan ?: return RootCore.Outcome.failed("Could not read zram")
        if (now.present && (now.disksize != prev.disksize || (prev.algorithm != null && prev.algorithm != now.algorithm) || (now.zram != null) != prev.swapOn)) {
            if (!RootZramCore.fitsInRam(now)) return tooFull(now)
            resize(shell, prev.disksize, prev.algorithm ?: now.algorithm, prev.swapOn)?.let { rescan(shell); return it }
        }
        if (prev.swappiness != null && prev.swappiness != now.swappiness) setSwappiness(shell, prev.swappiness)?.let { rescan(shell); return it }
        file.delete()
        rescan(shell)
        return RootCore.Outcome.OK
    }

    override fun status(ctx: Context, settings: JSONObject): JSONObject = RootZramCore.statusJson(scan, scannedAt)

    override fun action(ctx: Context, shell: RootShell, settings: JSONObject, action: String, body: JSONObject): RootCore.Outcome? = when (action) {
        "scan" -> rescan(shell) ?: if (scan?.present == true) RootCore.Outcome.OK else RootCore.Outcome.unsupported("This phone has no zram device")
        else -> null
    }
}
