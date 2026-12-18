package dev.homedroid

import org.json.JSONArray
import org.json.JSONObject

/**
 * Settings, detection and scripts for [RootZram]; no Android imports.
 *
 * zram is compressed swap in RAM: more apps and containers fit before Android starts killing them.
 * Android already sets one up (`/dev/block/zram0`); this changes its size, its compression
 * algorithm and how eagerly the kernel swaps (`vm.swappiness`). Each is optional: 0, "" and -1
 * mean "leave as it is". Resizing means switching the swap off first, which moves what is in it
 * back to RAM, so it is refused when that wouldn't fit ([fitsInRam]).
 *
 * A swap file on flash is left out on purpose: it wears the flash of a phone that runs all day.
 */
object RootZramCore {
    const val STATE_FILE = "root-zram.json"
    const val DEVICE = "/dev/block/zram0"
    const val SYSFS = "/sys/block/zram0"
    const val SWAPPINESS = "/proc/sys/vm/swappiness"
    const val MIN_MB = 128
    const val MAX_MB = 16384
    /** Kernels before 5.8 take 0 to 100; newer ones 0 to 200. A refused value is caught by the read-back. */
    const val MAX_SWAPPINESS = 200
    /** RAM kept free when everything in zram moves back to RAM during a resize. */
    const val RAM_MARGIN_KB = 200L * 1024
    /** Switching swap off can take a while when it holds a lot. */
    const val RESIZE_TIMEOUT_MS = 120_000L

    const val MIB = 1024L * 1024

    fun validAlgorithm(s: String) = Regex("[a-z0-9-]{1,24}").matches(s)

    data class Settings(val sizeMb: Int, val algorithm: String, val swappiness: Int) {
        fun json(): JSONObject = JSONObject().put("sizeMb", sizeMb).put("algorithm", algorithm).put("swappiness", swappiness)
    }

    val DEFAULT = Settings(0, "", -1)

    private fun wholeNumber(v: Any?): Int? = (v as? Number)?.takeIf { it.toDouble() == Math.floor(it.toDouble()) }?.toInt()

    /** Validates posted settings; fields that aren't posted keep their [current] value. */
    fun parse(posted: JSONObject, current: JSONObject): JSONObject {
        val base = lenient(current)
        var size = base.sizeMb; var algo = base.algorithm; var swappiness = base.swappiness
        if (posted.has("sizeMb")) size = wholeNumber(posted.opt("sizeMb"))?.takeIf { it == 0 || it in MIN_MB..MAX_MB }
            ?: throw RootCore.Invalid("invalid_size", "The size is $MIN_MB to $MAX_MB MB, or 0 to leave it")
        if (posted.has("algorithm")) {
            val v = (posted.opt("algorithm") as? String)?.trim() ?: throw RootCore.Invalid("invalid_algorithm", "Unknown compression algorithm")
            if (v.isNotEmpty() && !validAlgorithm(v)) throw RootCore.Invalid("invalid_algorithm", "Unknown compression algorithm")
            algo = v
        }
        if (posted.has("swappiness")) swappiness = wholeNumber(posted.opt("swappiness"))?.takeIf { it == -1 || it in 0..MAX_SWAPPINESS }
            ?: throw RootCore.Invalid("invalid_swappiness", "Swappiness is 0 to $MAX_SWAPPINESS, or -1 to leave it")
        return Settings(size, algo, swappiness).json()
    }

    /** The saved settings with defaults for anything missing or unusable (never throws). */
    fun lenient(j: JSONObject): Settings = Settings(
        j.optInt("sizeMb", 0).takeIf { it == 0 || it in MIN_MB..MAX_MB } ?: 0,
        j.optString("algorithm", "").trim().takeIf { it.isEmpty() || validAlgorithm(it) } ?: "",
        j.optInt("swappiness", -1).takeIf { it == -1 || it in 0..MAX_SWAPPINESS } ?: -1,
    )

    /** Prints zram0's size and algorithms, swappiness, memory and active swaps, each line marked. */
    fun scanScript(): String = listOf(
        "if [ -e $SYSFS/disksize ]; then echo \"HD_Z_DISK \$(cat $SYSFS/disksize 2>/dev/null)\"; echo \"HD_Z_ALGO \$(cat $SYSFS/comp_algorithm 2>/dev/null)\"; fi",
        "echo \"HD_Z_SWAPPINESS \$(cat $SWAPPINESS 2>/dev/null)\"",
        "grep -E '^(MemTotal|MemAvailable):' /proc/meminfo 2>/dev/null | while read -r l; do echo \"HD_Z_MEM \$l\"; done",
        "tail -n +2 /proc/swaps 2>/dev/null | while read -r l; do echo \"HD_Z_SWAP \$l\"; done",
    ).joinToString("\n")

    class Swap(val name: String, val sizeKb: Long, val usedKb: Long)

    class Scan(
        val present: Boolean,
        val disksize: Long,
        val algorithms: List<String>,
        val algorithm: String?,
        val swappiness: Int?,
        val memTotalKb: Long?,
        val memAvailableKb: Long?,
        val swaps: List<Swap>,
    ) {
        val zram: Swap? get() = swaps.firstOrNull { it.name == DEVICE || it.name.endsWith("/zram0") }
    }

    /** Reads [scanScript]'s output. `comp_algorithm` marks the one in use as `[name]`. */
    fun parseScan(output: String): Scan {
        var present = false; var disk = 0L; var algos = emptyList<String>(); var algo: String? = null
        var swappiness: Int? = null; var total: Long? = null; var avail: Long? = null
        val swaps = ArrayList<Swap>()
        for (raw in output.lines()) {
            val line = raw.trim()
            when {
                line.startsWith("HD_Z_DISK") -> { present = true; disk = line.removePrefix("HD_Z_DISK").trim().toLongOrNull() ?: 0L }
                line.startsWith("HD_Z_ALGO") -> {
                    val t = line.removePrefix("HD_Z_ALGO").trim().split(Regex("\\s+")).filter { it.isNotEmpty() }
                    algos = t.map { it.removePrefix("[").removeSuffix("]") }.filter(::validAlgorithm)
                    algo = t.firstOrNull { it.startsWith("[") && it.endsWith("]") }?.removePrefix("[")?.removeSuffix("]")?.takeIf(::validAlgorithm)
                }
                line.startsWith("HD_Z_SWAPPINESS") -> swappiness = line.removePrefix("HD_Z_SWAPPINESS").trim().toIntOrNull()
                line.startsWith("HD_Z_MEM ") -> {
                    val t = line.removePrefix("HD_Z_MEM ").split(Regex("\\s+"))
                    val kb = t.getOrNull(1)?.toLongOrNull()
                    when (t.firstOrNull()) { "MemTotal:" -> total = kb; "MemAvailable:" -> avail = kb }
                }
                line.startsWith("HD_Z_SWAP ") -> {
                    // "/dev/block/zram0  partition  3145724  1024  -2"
                    val t = line.removePrefix("HD_Z_SWAP ").split(Regex("\\s+"))
                    val size = t.getOrNull(2)?.toLongOrNull(); val used = t.getOrNull(3)?.toLongOrNull()
                    if (t.isNotEmpty() && size != null && used != null) swaps += Swap(t[0], size, used)
                }
            }
        }
        return Scan(present, disk, algos, algo, swappiness, total, avail, swaps)
    }

    /** zram0 as it was before the first change, so [RootZram.revert] can put it back. */
    data class Previous(val disksize: Long, val algorithm: String?, val swappiness: Int?, val swapOn: Boolean) {
        fun json(): String = JSONObject().put("disksize", disksize).put("algorithm", algorithm ?: "").put("swappiness", swappiness ?: -1).put("swapOn", swapOn).toString()
    }

    fun previousOf(s: Scan) = Previous(s.disksize, s.algorithm, s.swappiness, s.zram != null)

    fun parsePrevious(text: String): Previous? = try {
        val j = JSONObject(text)
        Previous(
            j.getLong("disksize").coerceAtLeast(0),
            j.optString("algorithm", "").takeIf(::validAlgorithm),
            j.optInt("swappiness", -1).takeIf { it in 0..MAX_SWAPPINESS },
            j.optBoolean("swapOn", false),
        )
    } catch (_: Exception) { null }

    /** The zram0 setup wanted: size in bytes and algorithm; null fields mean no change. */
    class Plan(val disksize: Long?, val algorithm: String?) {
        val resize get() = disksize != null || algorithm != null
    }

    /**
     * What [settings] change on [scan]. An algorithm the kernel doesn't offer is an error, since
     * writing it would fail after the swap was already switched off.
     */
    fun plan(scan: Scan, settings: Settings): Plan {
        val size = settings.sizeMb.takeIf { it > 0 }?.let { it * MIB }?.takeIf { it != scan.disksize }
        val algo = settings.algorithm.takeIf { it.isNotEmpty() && it != scan.algorithm }
        if (algo != null && scan.algorithms.isNotEmpty() && algo !in scan.algorithms)
            throw RootCore.Invalid("invalid_algorithm", "This kernel offers ${scan.algorithms.joinToString(", ")}")
        return Plan(size, algo)
    }

    /** Whether everything in zram fits back in RAM with [RAM_MARGIN_KB] to spare. Unknown memory counts as no. */
    fun fitsInRam(scan: Scan): Boolean {
        val used = scan.zram?.usedKb ?: return true
        val avail = scan.memAvailableKb ?: return false
        return used + RAM_MARGIN_KB <= avail
    }

    /**
     * Rebuilds zram0 with [disksize] bytes and [algorithm] (null = the one it has), and switches it
     * on as swap when [swapOn]. A disksize of 0 leaves it reset and unused. Prints `HD_Z_DONE` at
     * the end; each step that fails exits with its own status.
     */
    fun resizeScript(disksize: Long, algorithm: String?, swapOn: Boolean): String {
        val lines = mutableListOf(
            "swapoff $DEVICE 2>/dev/null",
            "echo 1 > $SYSFS/reset || exit 3",
        )
        if (algorithm != null) lines += "echo ${RootCore.quote(algorithm)} > $SYSFS/comp_algorithm || exit 4"
        if (disksize > 0) {
            lines += "echo $disksize > $SYSFS/disksize || exit 5"
            if (swapOn) {
                lines += "mkswap $DEVICE >/dev/null 2>&1 || exit 6"
                lines += "swapon $DEVICE || exit 7"
            }
        }
        lines += "echo HD_Z_DONE"
        return lines.joinToString("\n")
    }

    /** Writes [value] to swappiness and prints `HD_Z_SWAPPINESS <read back>`. */
    fun swappinessScript(value: Int): String = "echo $value > $SWAPPINESS 2>/dev/null; echo \"HD_Z_SWAPPINESS \$(cat $SWAPPINESS 2>/dev/null)\""

    fun done(output: String) = output.lines().any { it.trim() == "HD_Z_DONE" }

    fun statusJson(scan: Scan?, scannedAt: Long): JSONObject = JSONObject()
        .put("present", scan?.present ?: false)
        .put("sizeMb", scan?.let { it.disksize / MIB } ?: JSONObject.NULL)
        .put("algorithm", scan?.algorithm ?: JSONObject.NULL)
        .put("algorithms", JSONArray(scan?.algorithms ?: emptyList<String>()))
        .put("swappiness", scan?.swappiness ?: JSONObject.NULL)
        .put("usedMb", scan?.zram?.let { it.usedKb / 1024 } ?: JSONObject.NULL)
        .put("swapOn", scan?.zram != null)
        .put("memTotalMb", scan?.memTotalKb?.let { it / 1024 } ?: JSONObject.NULL)
        .put("memAvailableMb", scan?.memAvailableKb?.let { it / 1024 } ?: JSONObject.NULL)
        .put("scanned", scannedAt / 1000)
}
