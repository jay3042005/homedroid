package dev.homedroid

import org.json.JSONObject

/**
 * Settings, checks and decisions for [RootWifiWatchdog]; no Android imports.
 *
 * Every [CHECK_S] seconds the phone's Wi-Fi is checked: Wi-Fi is on, the interface has an IPv4
 * address, there is a default route through it, and the gateway (or the address the user chose)
 * answers. A router that ignores ping still answers ARP, so a gateway whose neighbour entry is
 * reachable after the ping also counts as up. After [Settings.failures] failed checks in a row,
 * Wi-Fi is switched off and on again. Restarts back off ([backoffS]) so a network that is really
 * gone isn't hammered, and a check that passes resets everything.
 */
object RootWifiWatchdogCore {
    const val CHECK_S = 60L
    const val DEFAULT_FAILURES = 3
    const val MIN_FAILURES = 2
    const val MAX_FAILURES = 10
    const val DEFAULT_IFACE = "wlan0"
    /** The wait after the first restart; it doubles after each restart that didn't help, up to [MAX_BACKOFF_S]. */
    const val BASE_BACKOFF_S = 300L
    const val MAX_BACKOFF_S = 3600L
    /** How long a check's ping waits for an answer. */
    const val PING_WAIT_S = 2

    fun validIface(s: String) = Regex("[A-Za-z0-9_.-]{1,15}").matches(s)

    /** A dotted IPv4 address, each part 0 to 255. */
    fun validIpv4(s: String): Boolean {
        val parts = s.split('.')
        return parts.size == 4 && parts.all { p -> p.isNotEmpty() && p.length <= 3 && p.all(Char::isDigit) && p.toInt() <= 255 }
    }

    data class Settings(val failures: Int, val target: String, val iface: String) {
        fun json(): JSONObject = JSONObject().put("failures", failures).put("target", target).put("iface", iface)
    }

    val DEFAULT = Settings(DEFAULT_FAILURES, "", DEFAULT_IFACE)

    /**
     * Validates posted settings; fields that aren't posted keep their [current] value. `failures`
     * is how many failed checks in a row restart Wi-Fi, `target` an IPv4 address to check instead
     * of the gateway ("" = the gateway), `iface` the Wi-Fi interface.
     */
    fun parse(posted: JSONObject, current: JSONObject): JSONObject {
        val base = lenient(current)
        var failures = base.failures; var target = base.target; var iface = base.iface
        if (posted.has("failures")) {
            val v = posted.opt("failures")
            failures = (v as? Number)?.takeIf { it.toDouble() == Math.floor(it.toDouble()) }?.toInt()?.takeIf { it in MIN_FAILURES..MAX_FAILURES }
                ?: throw RootCore.Invalid("invalid_failures", "Failed checks before a restart is $MIN_FAILURES to $MAX_FAILURES")
        }
        if (posted.has("target")) {
            val v = (posted.opt("target") as? String)?.trim() ?: throw RootCore.Invalid("invalid_target", "The address to check is an IPv4 address, or empty for the gateway")
            if (v.isNotEmpty() && !validIpv4(v)) throw RootCore.Invalid("invalid_target", "The address to check is an IPv4 address, or empty for the gateway")
            target = v
        }
        if (posted.has("iface")) {
            val v = (posted.opt("iface") as? String)?.trim() ?: ""
            if (!validIface(v)) throw RootCore.Invalid("invalid_iface", "The interface is a name like wlan0")
            iface = v
        }
        return Settings(failures, target, iface).json()
    }

    /** The saved settings with defaults for anything missing or unusable (never throws). */
    fun lenient(j: JSONObject): Settings = Settings(
        j.optInt("failures", DEFAULT_FAILURES).takeIf { it in MIN_FAILURES..MAX_FAILURES } ?: DEFAULT_FAILURES,
        j.optString("target", "").trim().takeIf { it.isEmpty() || validIpv4(it) } ?: "",
        j.optString("iface", DEFAULT_IFACE).trim().takeIf(::validIface) ?: DEFAULT_IFACE,
    )

    /** Prints Wi-Fi's on/off setting, the interface's IPv4 addresses and every IPv4 route, each line marked. */
    fun probeScript(iface: String): String {
        val i = RootCore.quote(iface)
        return listOf(
            "echo \"HD_WW_WIFI \$(settings get global wifi_on 2>/dev/null)\"",
            "ip -4 -o addr show dev $i 2>/dev/null | while read -r l; do echo \"HD_WW_ADDR \$l\"; done",
            "ip -4 route show table all 2>/dev/null | while read -r l; do echo \"HD_WW_ROUTE \$l\"; done",
        ).joinToString("\n")
    }

    class Probe(val wifiOn: Boolean?, val address: String?, val gateway: String?)

    /** Reads [probeScript]'s output for [iface]. */
    fun parseProbe(output: String, iface: String): Probe {
        var wifi: Boolean? = null
        var address: String? = null
        var gateway: String? = null
        for (raw in output.lines()) {
            val line = raw.trim()
            when {
                line.startsWith("HD_WW_WIFI") -> wifi = when (line.removePrefix("HD_WW_WIFI").trim()) {
                    "0" -> false
                    "1", "2", "3" -> true
                    else -> null
                }
                line.startsWith("HD_WW_ADDR ") && address == null -> {
                    // "<n>: wlan0    inet 192.168.1.5/24 brd ... scope global wlan0 ..."
                    val t = line.removePrefix("HD_WW_ADDR ").split(Regex("\\s+"))
                    val at = t.indexOf("inet")
                    if (at >= 0 && at + 1 < t.size) address = t[at + 1].substringBefore('/').takeIf(::validIpv4)
                }
                line.startsWith("HD_WW_ROUTE ") && gateway == null -> {
                    // "default via 192.168.1.1 dev wlan0 table wlan0 proto static"
                    val t = line.removePrefix("HD_WW_ROUTE ").split(Regex("\\s+"))
                    if (t.firstOrNull() != "default") continue
                    val dev = t.indexOf("dev").takeIf { it >= 0 && it + 1 < t.size }?.let { t[it + 1] }
                    val via = t.indexOf("via").takeIf { it >= 0 && it + 1 < t.size }?.let { t[it + 1] }
                    if (dev == iface && via != null && validIpv4(via)) gateway = via
                }
            }
        }
        return Probe(wifi, address, gateway)
    }

    /** Pings [target] once through [iface], then prints the result and the gateway's neighbour entry. */
    fun pingScript(iface: String, target: String, gateway: String?): String {
        val i = RootCore.quote(iface)
        val lines = mutableListOf("ping -c 1 -W $PING_WAIT_S -I $i ${RootCore.quote(target)} >/dev/null 2>&1; echo \"HD_WW_PING \$?\"")
        if (gateway != null) lines += "echo \"HD_WW_NEIGH \$(ip neigh show ${RootCore.quote(gateway)} dev $i 2>/dev/null | head -n 1)\""
        return lines.joinToString("\n")
    }

    /** Neighbour states that show the gateway answered ARP lately. */
    private val NEIGH_UP = setOf("REACHABLE", "DELAY", "PERMANENT", "NOARP")

    /** Whether [pingScript]'s output shows the network answered. */
    fun reachable(output: String): Boolean {
        var ping = false; var neigh = false
        for (raw in output.lines()) {
            val line = raw.trim()
            if (line == "HD_WW_PING 0") ping = true
            if (line.startsWith("HD_WW_NEIGH ")) neigh = line.split(Regex("\\s+")).any { it in NEIGH_UP }
        }
        return ping || neigh
    }

    enum class Health(val id: String) { UP("up"), WIFI_OFF("wifi_off"), NO_ADDRESS("no_address"), NO_GATEWAY("no_gateway"), UNREACHABLE("unreachable") }

    /** What the probe says without a ping; null when a ping decides. */
    fun preHealth(p: Probe, s: Settings): Health? = when {
        p.wifiOn == false -> Health.WIFI_OFF
        p.address == null -> Health.NO_ADDRESS
        p.gateway == null && s.target.isEmpty() -> Health.NO_GATEWAY
        else -> null
    }

    /** The address a check pings: the chosen target, or the gateway. */
    fun pingTarget(p: Probe, s: Settings): String? = s.target.ifEmpty { p.gateway }

    data class State(val failures: Int = 0, val restarts: Int = 0, val lastRestartAt: Long = 0L, val nextAllowedAt: Long = 0L)

    /** The wait after restart number [restarts] (1 = the first). */
    fun backoffS(restarts: Int): Long {
        if (restarts <= 1) return BASE_BACKOFF_S
        var s = BASE_BACKOFF_S
        repeat(restarts - 1) { s = minOf(s * 2, MAX_BACKOFF_S) }
        return s
    }

    /** The state after a check that found [health] at [nowMs], and whether to restart Wi-Fi now. */
    fun step(state: State, health: Health, nowMs: Long, s: Settings): Pair<State, Boolean> = when (health) {
        // Off is the user's choice (or airplane mode): never switch it back on.
        Health.WIFI_OFF -> state.copy(failures = 0) to false
        Health.UP -> State() to false
        else -> {
            val failures = state.failures + 1
            if (failures >= s.failures && nowMs >= state.nextAllowedAt) {
                val restarts = state.restarts + 1
                State(0, restarts, nowMs, nowMs + backoffS(restarts) * 1000) to true
            } else state.copy(failures = failures) to false
        }
    }

    /** Switches Wi-Fi off and on again in one script, so it is never left off. */
    fun restartScript(): String = listOf(
        "cmd wifi set-wifi-enabled disabled >/dev/null 2>&1 || svc wifi disable",
        "sleep 3",
        "cmd wifi set-wifi-enabled enabled >/dev/null 2>&1 || svc wifi enable",
        "echo HD_WW_RESTARTED",
    ).joinToString("\n")

    fun restarted(output: String) = output.lines().any { it.trim() == "HD_WW_RESTARTED" }

    fun statusJson(s: Settings, health: Health?, probe: Probe?, state: State, checkedAt: Long, running: Boolean): JSONObject = JSONObject()
        .put("iface", s.iface)
        .put("health", health?.id ?: JSONObject.NULL)
        .put("address", probe?.address ?: JSONObject.NULL)
        .put("gateway", probe?.gateway ?: JSONObject.NULL)
        .put("target", s.target.ifEmpty { probe?.gateway ?: "" })
        .put("failures", state.failures)
        .put("threshold", s.failures)
        .put("restarts", state.restarts)
        .put("lastRestart", state.lastRestartAt / 1000)
        .put("nextAllowed", state.nextAllowedAt / 1000)
        .put("checked", checkedAt / 1000)
        .put("checkS", CHECK_S)
        .put("running", running)
}
