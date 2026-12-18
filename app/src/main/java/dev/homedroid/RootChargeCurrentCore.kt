package dev.homedroid

import org.json.JSONObject

/**
 * Settings, detection and shell scripts for [RootChargeCurrent]; no Android imports.
 *
 * A charge current limit is a kernel file that caps how many microamps the charger puts into the
 * battery. Phones name it differently, and the file is picked by what exists on the phone, never by
 * its model name (a ROM can report any model). The first present control in [CONTROLS] is used.
 */
object RootChargeCurrentCore {
    const val STATE_FILE = "root-charge-current.json"
    const val MIN_MA = 100
    const val MAX_MA = 6000
    const val DEFAULT_MA = 1000
    /** How often the limit is read back and written again: charger and thermal drivers can replace it. */
    const val RECHECK_S = 300L

    enum class Format(val id: String) {
        /** The value is microamps in decimal (`power_supply/.../constant_charge_current_max`). */
        DECIMAL_UA("dec"),
        /** Microamps written in hexadecimal and read back in decimal: MediaTek's older charger manager (`chg1_current`). */
        HEX_UA("hex"),
        ;

        companion object { fun of(id: String) = values().firstOrNull { it.id == id } }
    }

    class Control(val path: String, val format: Format)

    /**
     * Known controls, in the order they are preferred. A glob stands for a device whose folder name
     * varies; [detectScript] expands it. MediaTek's older charger manager (Helio G85 phones such as
     * the POCO C65 / Redmi 13C) has only `chg1_current`; there `-1` (read as 4294967295) means no limit.
     */
    val CONTROLS = listOf(
        Control("/sys/class/power_supply/battery/constant_charge_current_max", Format.DECIMAL_UA),
        Control("/sys/class/power_supply/mtk-master-charger/constant_charge_current_max", Format.DECIMAL_UA),
        Control("/sys/devices/platform/charger/chg1_current", Format.HEX_UA),
        Control("/sys/bus/platform/drivers/charger/*/chg1_current", Format.HEX_UA),
        Control("/sys/class/power_supply/main/constant_charge_current_max", Format.DECIMAL_UA),
    )

    /** "No limit" on controls that keep the value as a signed int read back unsigned. */
    const val UNLIMITED_U32 = 4294967295L

    /** A path from the phone used in a script: under /sys, no `..`, plain characters only. */
    fun validPath(p: String) = p.startsWith("/sys/") && ".." !in p && Regex("[A-Za-z0-9_./:-]{1,200}").matches(p)

    /** Validates the posted settings: `ma` is a whole number of milliamps in [MIN_MA]..[MAX_MA]. */
    fun parseSettings(posted: JSONObject, current: JSONObject): JSONObject {
        val ma = if (posted.has("ma")) {
            val v = posted.opt("ma")
            if (v !is Number || v.toDouble() != Math.floor(v.toDouble())) throw RootCore.Invalid("invalid_ma", "The limit is a whole number of milliamps")
            v.toInt()
        } else current.optInt("ma", DEFAULT_MA)
        if (ma !in MIN_MA..MAX_MA) throw RootCore.Invalid("invalid_ma", "The limit is $MIN_MA to $MAX_MA mA")
        return JSONObject().put("ma", ma)
    }

    /** Prints `HD_CC <format> <path> <value>` for every known control on the phone. */
    fun detectScript(): String = CONTROLS.joinToString("\n") { c ->
        val loop = if ('*' in c.path) c.path else RootCore.quote(c.path)
        "for f in $loop; do [ -e \"\$f\" ] && echo \"HD_CC ${c.format.id} \$f \$(cat \"\$f\" 2>/dev/null | head -n 1)\"; done"
    }

    class Found(val path: String, val format: Format, val value: Long?)

    /** The controls [detectScript] listed, in [CONTROLS] order (as printed). */
    fun parseDetect(output: String): List<Found> = output.lines().mapNotNull { line ->
        val m = Regex("^HD_CC (\\w+) (\\S+) ?(.*)$").find(line.trim()) ?: return@mapNotNull null
        val format = Format.of(m.groupValues[1]) ?: return@mapNotNull null
        val path = m.groupValues[2]
        if (!validPath(path)) return@mapNotNull null
        Found(path, format, m.groupValues[3].trim().toLongOrNull())
    }

    fun pick(found: List<Found>): Found? = found.firstOrNull()

    /** The text written for [microamps] on a control of [format]. A negative value is "no limit" (-1). */
    fun encode(format: Format, microamps: Long): String = when (format) {
        Format.DECIMAL_UA -> microamps.toString()
        Format.HEX_UA -> if (microamps < 0 || microamps >= UNLIMITED_U32) "ffffffff" else java.lang.Long.toHexString(microamps)
    }

    /** Whether the read-back [value] means [microamps] was taken. */
    fun matches(format: Format, value: Long?, microamps: Long): Boolean = when {
        value == null -> false
        microamps < 0 || microamps >= UNLIMITED_U32 -> value == UNLIMITED_U32 || value == -1L
        else -> value == microamps
    }

    fun other(format: Format): Format = when (format) {
        Format.DECIMAL_UA -> Format.HEX_UA
        Format.HEX_UA -> Format.DECIMAL_UA
    }

    /** Whether [value] means "no limit" on either format. */
    fun isUnlimited(value: Long?): Boolean = value != null && (value < 0 || value >= UNLIMITED_U32)

    /** Whether two read-backs mean the same limit ("no limit" is 4294967295 or -1 depending on how the kernel prints it). */
    fun sameValue(a: Long?, b: Long?): Boolean = when {
        a == null || b == null -> false
        isUnlimited(a) || isUnlimited(b) -> isUnlimited(a) && isUnlimited(b)
        else -> a == b
    }

    /**
     * Formats to try, in order, when applying [microamps]. Once [learned] is true the saved format
     * is the only one written (a confirmed format is not swapped on a failed write); before that
     * decimal goes first, because writing a hex string to a decimal kernel fails its parser and
     * MediaTek's `chg1_current` stores 0 on a parse error, while a decimal string read as hex is
     * merely a higher limit the charger clamps.
     */
    fun writeOrder(preferred: Format, learned: Boolean): List<Format> =
        if (learned) listOf(preferred) else listOf(Format.DECIMAL_UA, Format.HEX_UA)

    /** What a decimal string for [microamps] reads back as when a kernel parses it as hexadecimal. */
    fun hexMisparse(microamps: Long): Long? {
        if (microamps < 0) return null
        val v = microamps.toString().toLongOrNull(16) ?: return null
        return if (v in 0..UNLIMITED_U32) v else null
    }

    /** What a hex string for [microamps] reads back as when a kernel parses it as decimal (null when it has letters). */
    fun decimalMisparseOfHex(microamps: Long): Long? {
        if (microamps < 0 || microamps >= UNLIMITED_U32) return null
        val v = encode(Format.HEX_UA, microamps).toLongOrNull(10) ?: return null
        return if (v in 0..UNLIMITED_U32) v else null
    }

    /** Whether a write of [microamps] in [format] that read back [back] should be retried in the other format. */
    fun shouldTryNext(format: Format, back: Long?, target: Long): Boolean {
        if (back == null || matches(format, back, target)) return false
        // A zero read-back for a positive target means the parser rejected the value or the kernel
        // zeroed it; try the other encoding even if it was already zero before.
        if (back == 0L && !sameValue(target, 0L)) return true
        return when (format) {
            Format.DECIMAL_UA -> back == hexMisparse(target)
            Format.HEX_UA -> back != 0L && back == decimalMisparseOfHex(target)
        }
    }

    /** The value to put back: 0 µA is a broken/disabled limit, so restore "no limit" instead. */
    fun restoreValue(value: Long?): Long = if (value == null || value == 0L) UNLIMITED_U32 else value

    /** Formats to try when putting the previous value back after every apply attempt failed. */
    fun restoreOrder(preferred: Format, tried: List<Pair<Format, Long?>>, target: Long): List<Format> {
        if (tried.isEmpty()) return listOf(preferred, other(preferred))
        if (tried.size == 1) {
            val only = tried[0].first
            return listOf(only, other(only))
        }
        val dec = tried.firstOrNull { it.first == Format.DECIMAL_UA }?.second
        val hex = tried.firstOrNull { it.first == Format.HEX_UA }?.second
        // Decimal read back as hex: the kernel parses hexadecimal.
        if (dec != null && dec == hexMisparse(target)) return listOf(Format.HEX_UA, Format.DECIMAL_UA)
        // Hex read back as decimal: the kernel parses decimal.
        if (hex != null && hex == decimalMisparseOfHex(target)) return listOf(Format.DECIMAL_UA, Format.HEX_UA)
        // Hex zeroed the control: the decimal parser is the likely one.
        if (hex != null && hex == 0L) return listOf(Format.DECIMAL_UA, Format.HEX_UA)
        // Decimal zeroed it while hex stored something: the hex parser is the likely one.
        if (dec != null && dec == 0L && hex != null && hex != 0L) return listOf(Format.HEX_UA, Format.DECIMAL_UA)
        return listOf(preferred, other(preferred))
    }

    /** Writes [microamps] to [path] and prints `HD_CC_SET <value read back>`. */
    fun writeScript(path: String, format: Format, microamps: Long): String {
        val f = RootCore.quote(path)
        return "printf '%s\\n' ${RootCore.quote(encode(format, microamps))} 2>/dev/null > $f; echo \"HD_CC_SET \$(cat $f 2>/dev/null | head -n 1)\""
    }

    /** The value read back by [writeScript]; null when nothing could be read. */
    fun parseSet(output: String): Long? = output.lines().firstNotNullOfOrNull { Regex("^HD_CC_SET (-?\\d+)$").find(it.trim())?.groupValues?.get(1)?.toLongOrNull() }

    /** What was there before the first change: one control and its value. [detected] says [format] was confirmed by a write. */
    class Previous(val path: String, val format: Format, val value: Long, val detected: Boolean = false)

    fun previousJson(p: Previous): String = JSONObject().put("path", p.path).put("format", p.format.id).put("value", p.value).put("detected", p.detected).toString()

    fun parsePrevious(text: String): Previous? = try {
        val j = JSONObject(text)
        val path = j.getString("path")
        val format = Format.of(j.getString("format"))
        if (!validPath(path) || format == null || !j.has("value")) null else Previous(path, format, j.getLong("value"), j.optBoolean("detected", false))
    } catch (_: Exception) { null }


    /** The limit shown for a read-back value: milliamps, or null for "no limit" or nothing read. */
    fun shownMa(format: Format?, value: Long?): Int? = when {
        value == null || format == null -> null
        value < 0 || value >= UNLIMITED_U32 -> null
        else -> (value / 1000).toInt()
    }

    fun statusJson(found: Found?, scannedAt: Long, appliedMa: Int?): JSONObject = JSONObject()
        .put("control", found?.path ?: JSONObject.NULL)
        .put("format", found?.format?.id ?: JSONObject.NULL)
        .put("currentMa", shownMa(found?.format, found?.value) ?: JSONObject.NULL)
        .put("scanned", scannedAt / 1000)
        .put("appliedMa", appliedMa ?: JSONObject.NULL)
        .put("recheckS", RECHECK_S)
}
