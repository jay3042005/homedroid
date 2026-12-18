package dev.homedroid

import android.content.Context
import org.json.JSONObject
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit

/**
 * "Wi-Fi watchdog": checks every minute that the phone is still on the network and switches Wi-Fi
 * off and on again after a few failed checks in a row. A home server that quietly drops off Wi-Fi
 * (a router reboot, a stuck driver) is otherwise unreachable until someone touches the phone.
 *
 * The checks and the decision are in [RootWifiWatchdogCore]. It never switches Wi-Fi on when it was
 * off, and restarts back off so a network that is really gone isn't hammered. It changes no setting
 * to undo, so [revert] only stops the timer. It runs only while the server runs ([revertOnStop]).
 */
object RootWifiWatchdog : RootFeature {
    override val id = "wifi-watchdog"
    override val revertOnStop = true

    private val lock = Any()
    private var timer: ScheduledExecutorService? = null
    @Volatile private var state = RootWifiWatchdogCore.State()
    @Volatile private var health: RootWifiWatchdogCore.Health? = null
    @Volatile private var probe: RootWifiWatchdogCore.Probe? = null
    @Volatile private var checkedAt = 0L

    override fun settings(posted: JSONObject, current: JSONObject): JSONObject = RootWifiWatchdogCore.parse(posted, current)

    override fun apply(ctx: Context, shell: RootShell, settings: JSONObject): RootCore.Outcome {
        val app = ctx.applicationContext
        synchronized(lock) {
            if (timer == null) {
                state = RootWifiWatchdogCore.State()
                val s = RootWifiWatchdogCore.CHECK_S
                timer = Executors.newSingleThreadScheduledExecutor { r -> Thread(r, "root-wifi-watchdog").apply { isDaemon = true } }.also {
                    it.scheduleWithFixedDelay({ tick(app) }, s, s, TimeUnit.SECONDS)
                }
            }
        }
        return RootCore.Outcome.OK
    }

    override fun revert(ctx: Context, shell: RootShell, settings: JSONObject): RootCore.Outcome {
        synchronized(lock) { timer?.shutdownNow(); timer = null }
        state = RootWifiWatchdogCore.State()
        health = null
        return RootCore.Outcome.OK
    }

    /** One check; restarts Wi-Fi when [RootWifiWatchdogCore.step] says so. */
    private fun check(root: Root, s: RootWifiWatchdogCore.Settings): RootWifiWatchdogCore.Health? {
        val r = root.run(RootWifiWatchdogCore.probeScript(s.iface))
        if (r.code == RootCore.TIMEOUT_CODE || r.code == RootCore.NO_SHELL_CODE) return null
        val p = RootWifiWatchdogCore.parseProbe(r.output, s.iface)
        probe = p
        RootWifiWatchdogCore.preHealth(p, s)?.let { return it }
        val target = RootWifiWatchdogCore.pingTarget(p, s) ?: return RootWifiWatchdogCore.Health.NO_GATEWAY
        val ping = root.run(RootWifiWatchdogCore.pingScript(s.iface, target, p.gateway))
        if (ping.code == RootCore.TIMEOUT_CODE || ping.code == RootCore.NO_SHELL_CODE) return null
        return if (RootWifiWatchdogCore.reachable(ping.output)) RootWifiWatchdogCore.Health.UP else RootWifiWatchdogCore.Health.UNREACHABLE
    }

    private fun tick(ctx: Context) {
        try {
            val root = Root.get(ctx)
            if (!root.ready || !Config(ctx).rootFeatureEnabled(id)) return
            val s = RootWifiWatchdogCore.lenient(root.settingsOf(id))
            // A check that couldn't run (root busy or gone) says nothing about Wi-Fi: no change.
            val h = check(root, s) ?: return
            health = h
            checkedAt = System.currentTimeMillis()
            val (next, restart) = RootWifiWatchdogCore.step(state, h, checkedAt, s)
            state = next
            if (!restart) return
            Jobs.line("Wi-Fi watchdog: ${h.id.replace('_', ' ')} after ${s.failures} checks, restarting Wi-Fi")
            val r = root.run(RootWifiWatchdogCore.restartScript())
            if (!RootWifiWatchdogCore.restarted(r.output)) Jobs.line("Wi-Fi watchdog: could not restart Wi-Fi (${r.outcome.detail.ifEmpty { r.outcome.code }})")
        } catch (e: Exception) {
            Jobs.line("Wi-Fi watchdog: ${e.message ?: e.javaClass.simpleName}")
        }
    }

    override fun status(ctx: Context, settings: JSONObject): JSONObject =
        RootWifiWatchdogCore.statusJson(RootWifiWatchdogCore.lenient(settings), health, probe, state, checkedAt, synchronized(lock) { timer != null })
}
