package dev.homedroid

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test

class RootZramCoreTest {
    private val scanOut = """
        HD_Z_DISK 3221225472
        HD_Z_ALGO lzo [lzo-rle] lz4
        HD_Z_SWAPPINESS 100
        HD_Z_MEM MemTotal:        3825600 kB
        HD_Z_MEM MemAvailable:    1200000 kB
        HD_Z_SWAP /dev/block/zram0                        partition	3145724		512000		-2
    """.trimIndent()

    private fun invalid(posted: String): String = try {
        RootZramCore.parse(JSONObject(posted), JSONObject()); fail(posted); ""
    } catch (e: RootCore.Invalid) { e.code }

    @Test fun settingsAreValidated() {
        assertEquals(RootZramCore.DEFAULT.json().toString(), RootZramCore.parse(JSONObject(), JSONObject()).toString())
        val s = RootZramCore.parse(JSONObject("{\"sizeMb\":2048,\"algorithm\":\"lz4\",\"swappiness\":60}"), JSONObject())
        assertEquals(2048, s.getInt("sizeMb")); assertEquals("lz4", s.getString("algorithm")); assertEquals(60, s.getInt("swappiness"))
        assertEquals("invalid_size", invalid("{\"sizeMb\":64}"))
        assertEquals("invalid_size", invalid("{\"sizeMb\":99999}"))
        assertEquals("invalid_algorithm", invalid("{\"algorithm\":\"lz4; reboot\"}"))
        assertEquals("invalid_swappiness", invalid("{\"swappiness\":201}"))
        assertEquals(RootZramCore.DEFAULT, RootZramCore.lenient(JSONObject("{\"sizeMb\":1,\"algorithm\":\"A B\",\"swappiness\":-5}")))
    }

    @Test fun parsesTheScan() {
        val s = RootZramCore.parseScan(scanOut)
        assertTrue(s.present)
        assertEquals(3L * 1024 * 1024 * 1024, s.disksize)
        assertEquals(listOf("lzo", "lzo-rle", "lz4"), s.algorithms)
        assertEquals("lzo-rle", s.algorithm)
        assertEquals(100, s.swappiness)
        assertEquals(1200000L, s.memAvailableKb)
        assertEquals(512000L, s.zram!!.usedKb)
        assertFalse(RootZramCore.parseScan("HD_Z_SWAPPINESS 60").present)
        assertNull(RootZramCore.parseScan("HD_Z_SWAPPINESS 60").zram)
    }

    @Test fun plansOnlyWhatChanges() {
        val scan = RootZramCore.parseScan(scanOut)
        assertFalse(RootZramCore.plan(scan, RootZramCore.DEFAULT).resize)
        assertFalse(RootZramCore.plan(scan, RootZramCore.Settings(3072, "lzo-rle", 100)).resize)
        val p = RootZramCore.plan(scan, RootZramCore.Settings(2048, "lz4", -1))
        assertEquals(2048L * RootZramCore.MIB, p.disksize); assertEquals("lz4", p.algorithm)
        try { RootZramCore.plan(scan, RootZramCore.Settings(0, "zstd", -1)); fail() } catch (e: RootCore.Invalid) { assertEquals("invalid_algorithm", e.code) }
    }

    @Test fun resizingNeedsRoomInRam() {
        val scan = RootZramCore.parseScan(scanOut)
        assertTrue(RootZramCore.fitsInRam(scan))
        assertFalse(RootZramCore.fitsInRam(RootZramCore.parseScan(scanOut.replace("1200000 kB", "600000 kB"))))
        assertTrue(RootZramCore.fitsInRam(RootZramCore.parseScan("HD_Z_DISK 0")))
    }

    @Test fun resizeScriptOrder() {
        val lines = RootZramCore.resizeScript(2048L * RootZramCore.MIB, "lz4", true).lines()
        assertEquals("swapoff /dev/block/zram0 2>/dev/null", lines[0])
        assertEquals("echo 1 > /sys/block/zram0/reset || exit 3", lines[1])
        assertEquals("echo 'lz4' > /sys/block/zram0/comp_algorithm || exit 4", lines[2])
        assertEquals("echo 2147483648 > /sys/block/zram0/disksize || exit 5", lines[3])
        assertEquals("swapon /dev/block/zram0 || exit 7", lines[5])
        assertEquals("HD_Z_DONE", lines.last().removePrefix("echo "))
        // Size 0 leaves zram reset and unused.
        assertFalse("swapon" in RootZramCore.resizeScript(0, null, true))
        assertTrue(RootZramCore.done("HD_Z_DONE\n"))
    }

    @Test fun thePreviousStateRoundTrips() {
        val prev = RootZramCore.previousOf(RootZramCore.parseScan(scanOut))
        assertEquals(prev, RootZramCore.parsePrevious(prev.json()))
        assertTrue(prev.swapOn)
        assertNull(RootZramCore.parsePrevious("nope"))
    }

    @Test fun statusInMegabytes() {
        val j = RootZramCore.statusJson(RootZramCore.parseScan(scanOut), 2_000)
        assertEquals(3072, j.getInt("sizeMb")); assertEquals(500, j.getInt("usedMb")); assertEquals("lzo-rle", j.getString("algorithm"))
        assertEquals(3, j.getJSONArray("algorithms").length())
        assertFalse(RootZramCore.statusJson(null, 0).getBoolean("present"))
    }
}
