package dev.homedroid

import dev.homedroid.RootChargeCurrentCore.Format
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test

class RootChargeCurrentCoreTest {
    @Test fun settingsAreWholeMilliampsInRange() {
        assertEquals(1000, RootChargeCurrentCore.parseSettings(JSONObject(), JSONObject()).getInt("ma"))
        assertEquals(1500, RootChargeCurrentCore.parseSettings(JSONObject("{\"ma\":1500}"), JSONObject()).getInt("ma"))
        assertEquals(700, RootChargeCurrentCore.parseSettings(JSONObject(), JSONObject("{\"ma\":700}")).getInt("ma"))
        for (bad in listOf("{\"ma\":50}", "{\"ma\":7000}", "{\"ma\":1500.5}", "{\"ma\":\"1500\"}")) {
            try { RootChargeCurrentCore.parseSettings(JSONObject(bad), JSONObject()); fail(bad) } catch (e: RootCore.Invalid) { assertEquals("invalid_ma", e.code) }
        }
    }

    @Test fun pathsFromThePhoneAreChecked() {
        assertTrue(RootChargeCurrentCore.validPath("/sys/devices/platform/charger/chg1_current"))
        assertTrue(RootChargeCurrentCore.validPath("/sys/bus/platform/drivers/charger/soc:charger/chg1_current"))
        assertFalse(RootChargeCurrentCore.validPath("/proc/x"))
        assertFalse(RootChargeCurrentCore.validPath("/sys/../data/x"))
        assertFalse(RootChargeCurrentCore.validPath("/sys/a b"))
        assertFalse(RootChargeCurrentCore.validPath("/sys/a;reboot"))
    }

    @Test fun detectionKeepsTheListedOrderAndPicksTheFirst() {
        val out = """
            HD_CC hex /sys/devices/platform/charger/chg1_current 4294967295
            noise
            HD_CC dec /sys/class/power_supply/main/constant_charge_current_max 2000000
            HD_CC bad /sys/x 1
            HD_CC dec /sys/a;b 1
            HD_CC dec /sys/class/power_supply/battery/constant_charge_current_max
        """.trimIndent()
        val found = RootChargeCurrentCore.parseDetect(out)
        assertEquals(3, found.size)
        val pick = RootChargeCurrentCore.pick(found)!!
        assertEquals("/sys/devices/platform/charger/chg1_current", pick.path)
        assertEquals(Format.HEX_UA, pick.format)
        assertEquals(4294967295L, pick.value)
        assertNull(found[2].value)
        assertNull(RootChargeCurrentCore.pick(RootChargeCurrentCore.parseDetect("")))
    }

    @Test fun detectScriptQuotesPathsAndExpandsGlobs() {
        val lines = RootChargeCurrentCore.detectScript().lines()
        assertEquals(RootChargeCurrentCore.CONTROLS.size, lines.size)
        assertTrue(lines[0].startsWith("for f in '/sys/class/power_supply/battery/constant_charge_current_max'; do"))
        assertTrue(lines.any { it.startsWith("for f in /sys/bus/platform/drivers/charger/*/chg1_current; do") })
        assertTrue(lines.all { "HD_CC " in it })
    }

    @Test fun mediaTekTakesHexAndReadsBackDecimal() {
        assertEquals("f4240", RootChargeCurrentCore.encode(Format.HEX_UA, 1_000_000))
        assertEquals("1000000", RootChargeCurrentCore.encode(Format.DECIMAL_UA, 1_000_000))
        assertEquals("ffffffff", RootChargeCurrentCore.encode(Format.HEX_UA, -1))
        assertTrue(RootChargeCurrentCore.matches(Format.HEX_UA, 1_000_000, 1_000_000))
        assertTrue(RootChargeCurrentCore.matches(Format.HEX_UA, 4294967295L, -1))
        assertTrue(RootChargeCurrentCore.matches(Format.HEX_UA, -1, 4294967295L))
        assertFalse(RootChargeCurrentCore.matches(Format.DECIMAL_UA, 2_000_000, 1_000_000))
        assertFalse(RootChargeCurrentCore.matches(Format.DECIMAL_UA, null, 1_000_000))
    }

    @Test fun writeScriptReadsBack() {
        val s = RootChargeCurrentCore.writeScript("/sys/devices/platform/charger/chg1_current", Format.HEX_UA, 1_500_000)
        assertEquals("printf '%s\\n' '16e360' 2>/dev/null > '/sys/devices/platform/charger/chg1_current'; echo \"HD_CC_SET \$(cat '/sys/devices/platform/charger/chg1_current' 2>/dev/null | head -n 1)\"", s)
        assertEquals(1_500_000L, RootChargeCurrentCore.parseSet("x\nHD_CC_SET 1500000\n"))
        assertEquals(-1L, RootChargeCurrentCore.parseSet("HD_CC_SET -1"))
        assertNull(RootChargeCurrentCore.parseSet("HD_CC_SET "))
    }

    @Test fun thePreviousValueRoundTrips() {
        val p = RootChargeCurrentCore.Previous("/sys/devices/platform/charger/chg1_current", Format.HEX_UA, 4294967295L)
        val back = RootChargeCurrentCore.parsePrevious(RootChargeCurrentCore.previousJson(p))!!
        assertEquals(p.path, back.path); assertEquals(p.format, back.format); assertEquals(p.value, back.value)
        assertNull(RootChargeCurrentCore.parsePrevious(""))
        assertNull(RootChargeCurrentCore.parsePrevious("{\"path\":\"/data/x\",\"format\":\"dec\",\"value\":1}"))
        assertNull(RootChargeCurrentCore.parsePrevious("{\"path\":\"/sys/x\",\"format\":\"oct\",\"value\":1}"))
    }

    @Test fun statusShowsMilliampsOrNoLimit() {
        val f = RootChargeCurrentCore.Found("/sys/devices/platform/charger/chg1_current", Format.HEX_UA, 4294967295L)
        val s = RootChargeCurrentCore.statusJson(f, 5_000, 1200)
        assertEquals("/sys/devices/platform/charger/chg1_current", s.getString("control"))
        assertTrue(s.isNull("currentMa"))
        assertEquals(1200, s.getInt("appliedMa"))
        assertEquals(5, s.getLong("scanned"))
        assertEquals(800, RootChargeCurrentCore.shownMa(Format.DECIMAL_UA, 800_000))
        assertTrue(RootChargeCurrentCore.statusJson(null, 0, null).isNull("control"))
    }
}
