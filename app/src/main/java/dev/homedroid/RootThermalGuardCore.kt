package dev.homedroid

import org.json.JSONArray
import org.json.JSONObject

/** Settings and decisions for [RootThermalGuard]; no Android imports. Temperatures are whole °C of the battery. */
object RootThermalGuardCore {
    const val DEFAULT_HIGH = 45
    const val DEFAULT_LOW = 40
    const val MIN_C = 30
    const val MAX_C = 60
    /** The narrowest band: modules that stop and start every minute would do more harm than the heat. */
    const val MIN_GAP = 3
    const val MAX_MODULES = 64
    /** How often the battery temperature is read. */
    const val CHECK_S = 30L
    /** The key [PausedApps] holds the modules under. */
    const val HOLD_KEY = "thermal-guard"

    /** Module ids as the catalog writes them. */
    fun validModuleId(s: String) = Regex("[a-z0-9][a-z0-9._-]{0,63}").matches(s)

    data class Settings(val high: Int, val low: Int, val modules: List<String>) {
        fun json(): JSONObject = JSONObject().put("high", high).put("low", low).put("modules", JSONArray(modules))
    }

    val DEFAULT = Settings(DEFAULT_HIGH, DEFAULT_LOW, emptyList())

    private fun wholeNumber(v: Any?): Int? = (v as? Number)?.takeIf { it.toDouble() == Math.floor(it.toDouble()) }?.toInt()

    /** Validates posted settings; fields that aren't posted keep their [current] value (or the default). */
    fun parse(posted: JSONObject, current: JSONObject): JSONObject {
        val base = lenient(current)
        var high = base.high; var low = base.low; var modules = base.modules
        if (posted.has("high")) high = wholeNumber(posted.opt("high"))?.takeIf { it in MIN_C..MAX_C }
            ?: throw RootCore.Invalid("invalid_temp", "Temperatures are whole degrees from $MIN_C to $MAX_C °C")
        if (posted.has("low")) low = wholeNumber(posted.opt("low"))?.takeIf { it in MIN_C..MAX_C }
            ?: throw RootCore.Invalid("invalid_temp", "Temperatures are whole degrees from $MIN_C to $MAX_C °C")
        if (high - low < MIN_GAP) throw RootCore.Invalid("invalid_band", "Resume at least $MIN_GAP °C below the pause temperature")
        if (posted.has("modules")) {
            val a = posted.optJSONArray("modules") ?: throw RootCore.Invalid("invalid_modules", "modules is a list of module ids")
            if (a.length() > MAX_MODULES) throw RootCore.Invalid("invalid_modules", "At most $MAX_MODULES modules")
            val list = ArrayList<String>()
            for (i in 0 until a.length()) {
                val id = (a.opt(i) as? String)?.trim()?.takeIf(::validModuleId) ?: throw RootCore.Invalid("invalid_modules", "modules is a list of module ids")
                if (id !in list) list += id
            }
            modules = list
        }
        return Settings(high, low, modules).json()
    }

    /** The saved settings with defaults for anything missing or unusable (never throws). */
    fun lenient(j: JSONObject): Settings {
        val high = j.optInt("high", DEFAULT_HIGH).takeIf { it in MIN_C..MAX_C } ?: DEFAULT_HIGH
        val low = j.optInt("low", DEFAULT_LOW).takeIf { it in MIN_C..MAX_C && high - it >= MIN_GAP } ?: (high - (DEFAULT_HIGH - DEFAULT_LOW))
        val modules = j.optJSONArray("modules")?.let { a -> (0 until a.length()).mapNotNull { (a.opt(it) as? String)?.takeIf(::validModuleId) }.distinct().take(MAX_MODULES) } ?: emptyList()
        return Settings(high, low, modules)
    }

    enum class Action { PAUSE, RESUME }

    /**
     * What to do at [tempC] (null: no reading). Modules are paused once the battery reaches [Settings.high]
     * and resumed once it has cooled to [Settings.low]; in between nothing changes. A missing reading never
     * pauses anything, and resumes modules that are held, so a broken sensor can't keep them stopped.
     */
    fun decide(tempC: Double?, paused: Boolean, s: Settings): Action? = when {
        tempC == null || tempC.isNaN() -> if (paused) Action.RESUME else null
        !paused && tempC >= s.high && s.modules.isNotEmpty() -> Action.PAUSE
        paused && tempC <= s.low -> Action.RESUME
        else -> null
    }

    /** The modules to hold: the chosen ones that are installed, in the chosen order. */
    fun toHold(chosen: List<String>, installed: Collection<String>): List<String> = chosen.filter { it in installed }

    /** A battery temperature from Android's tenths of a degree; null for "no battery data" (0) or a broken reading. */
    fun celsius(tenths: Int): Double? = (tenths / 10.0).takeIf { tenths != 0 && it in -20.0..100.0 }

    fun statusJson(s: Settings, tempC: Double?, held: List<String>, since: Long, modules: List<Pair<String, String>>): JSONObject = JSONObject()
        .put("high", s.high).put("low", s.low)
        .put("tempC", tempC?.let { Math.round(it * 10) / 10.0 } ?: JSONObject.NULL)
        .put("paused", JSONArray(held))
        .put("since", since / 1000)
        .put("modules", JSONArray(modules.map { (id, name) -> JSONObject().put("id", id).put("name", name) }))
}
