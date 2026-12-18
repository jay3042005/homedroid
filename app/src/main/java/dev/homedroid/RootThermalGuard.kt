package dev.homedroid

import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import org.json.JSONObject
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit

/**
 * "Thermal guard": while the battery is hot, the modules the user picked are stopped, and they start
 * again once it has cooled down. Heat is what wears out a phone that stays plugged in, and a heavy
 * module (media transcoding, AI, a game server) is what heats it.
 *
 * The temperature is Android's own battery reading, the same on every phone, so nothing depends on
 * the model name or the kernel's file names. Modules are held through [PausedApps] and stopped and
 * started by a supervisor reconcile, like an update does; their data and settings are untouched. It
 * runs only while the server runs ([revertOnStop]), and anything it held is let go when it stops.
 */
object RootThermalGuard : RootFeature {
    override val id = "thermal-guard"
    override val revertOnStop = true

    private val lock = Any()
    private var timer: ScheduledExecutorService? = null
    @Volatile private var lastTemp: Double? = null
    @Volatile private var since = 0L

    override fun settings(posted: JSONObject, current: JSONObject): JSONObject = RootThermalGuardCore.parse(posted, current)

    override fun apply(ctx: Context, shell: RootShell, settings: JSONObject): RootCore.Outcome {
        val app = ctx.applicationContext
        synchronized(lock) {
            if (timer == null) {
                timer = Executors.newSingleThreadScheduledExecutor { r -> Thread(r, "root-thermal-guard").apply { isDaemon = true } }.also {
                    it.scheduleWithFixedDelay({ tick(app) }, 0, RootThermalGuardCore.CHECK_S, TimeUnit.SECONDS)
                }
            }
        }
        // Settings may have changed: hold exactly the modules chosen now if it is holding any.
        val held = PausedApps.heldBy(RootThermalGuardCore.HOLD_KEY)
        if (held.isNotEmpty()) {
            val next = RootThermalGuardCore.toHold(RootThermalGuardCore.lenient(settings).modules, installed(app).map { it.first })
            if (PausedApps.hold(RootThermalGuardCore.HOLD_KEY, next)) reconcile(app)
        }
        return RootCore.Outcome.OK
    }

    override fun revert(ctx: Context, shell: RootShell, settings: JSONObject): RootCore.Outcome {
        synchronized(lock) { timer?.shutdownNow(); timer = null }
        if (PausedApps.release(RootThermalGuardCore.HOLD_KEY)) {
            Jobs.line("Thermal guard: off, starting the paused modules again")
            reconcile(ctx.applicationContext)
        }
        since = 0L
        return RootCore.Outcome.OK
    }

    private fun batteryTemp(ctx: Context): Double? {
        val b = ctx.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED)) ?: return null
        return RootThermalGuardCore.celsius(b.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, 0))
    }

    /** Installed modules that run services: (id, name). Reads the catalog and install markers only. */
    private fun installed(ctx: Context): List<Pair<String, String>> = try {
        Apps(ctx, Paths(ctx)).installed().filter { it.services.isNotEmpty() }.map { it.id to it.name }
    } catch (_: Exception) { emptyList() }

    private fun reconcile(ctx: Context) {
        if (ServerService.active) try { ServerService.reconcile(ctx) } catch (e: Exception) { Jobs.line("Thermal guard: ${e.message ?: e.javaClass.simpleName}") }
    }

    private fun tick(ctx: Context) {
        try {
            if (!Config(ctx).rootFeatureEnabled(id)) return
            val s = RootThermalGuardCore.lenient(Root.get(ctx).settingsOf(id))
            val temp = batteryTemp(ctx)
            lastTemp = temp
            val paused = PausedApps.heldBy(RootThermalGuardCore.HOLD_KEY).isNotEmpty()
            when (RootThermalGuardCore.decide(temp, paused, s)) {
                RootThermalGuardCore.Action.PAUSE -> {
                    val ids = RootThermalGuardCore.toHold(s.modules, installed(ctx).map { it.first })
                    if (ids.isEmpty()) return
                    PausedApps.hold(RootThermalGuardCore.HOLD_KEY, ids)
                    since = System.currentTimeMillis()
                    Jobs.line("Thermal guard: battery at ${"%.1f".format(temp)} °C, pausing ${ids.joinToString(", ")}")
                    reconcile(ctx)
                }
                RootThermalGuardCore.Action.RESUME -> {
                    PausedApps.release(RootThermalGuardCore.HOLD_KEY)
                    since = 0L
                    Jobs.line(if (temp == null) "Thermal guard: no battery temperature, starting the paused modules again"
                        else "Thermal guard: battery down to ${"%.1f".format(temp)} °C, starting the paused modules again")
                    reconcile(ctx)
                }
                null -> {}
            }
        } catch (e: Exception) {
            Jobs.line("Thermal guard: ${e.message ?: e.javaClass.simpleName}")
        }
    }

    override fun status(ctx: Context, settings: JSONObject): JSONObject {
        val s = RootThermalGuardCore.lenient(settings)
        val temp = lastTemp ?: try { batteryTemp(ctx) } catch (_: Exception) { null }
        return RootThermalGuardCore.statusJson(s, temp, PausedApps.heldBy(RootThermalGuardCore.HOLD_KEY).sorted(), since, installed(ctx))
            .put("running", synchronized(lock) { timer != null })
    }
}
