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
        assertFalse(back.detected)
        val detected = RootChargeCurrentCore.Previous(p.path, Format.DECIMAL_UA, 3_200_000L, detected = true)
        val back2 = RootChargeCurrentCore.parsePrevious(RootChargeCurrentCore.previousJson(detected))!!
        assertEquals(Format.DECIMAL_UA, back2.format); assertTrue(back2.detected)
        // Older state files without "detected" still parse.
        assertEquals(Format.HEX_UA, RootChargeCurrentCore.parsePrevious("{\"path\":\"/sys/x\",\"format\":\"hex\",\"value\":1}")!!.format)
        assertNull(RootChargeCurrentCore.parsePrevious(""))
        assertNull(RootChargeCurrentCore.parsePrevious("{\"path\":\"/data/x\",\"format\":\"dec\",\"value\":1}"))
        assertNull(RootChargeCurrentCore.parsePrevious("{\"path\":\"/sys/x\",\"format\":\"oct\",\"value\":1}"))
    }

    @Test fun encodeAndMatchesTreatNoLimitInBothFormats() {
        assertEquals("-1", RootChargeCurrentCore.encode(Format.DECIMAL_UA, -1))
        assertEquals("4294967295", RootChargeCurrentCore.encode(Format.DECIMAL_UA, RootChargeCurrentCore.UNLIMITED_U32))
        assertTrue(RootChargeCurrentCore.matches(Format.DECIMAL_UA, 4294967295L, -1))
        assertTrue(RootChargeCurrentCore.matches(Format.DECIMAL_UA, -1L, RootChargeCurrentCore.UNLIMITED_U32))
        assertTrue(RootChargeCurrentCore.sameValue(4294967295L, -1L))
        assertFalse(RootChargeCurrentCore.sameValue(4294967295L, 0L))
        assertFalse(RootChargeCurrentCore.sameValue(null, 0L))
    }

    @Test fun unknownControlsStartWithDecimalThenHexAndLearnedOnesUseOneFormat() {
        assertEquals(listOf(Format.DECIMAL_UA, Format.HEX_UA), RootChargeCurrentCore.writeOrder(Format.HEX_UA, learned = false))
        assertEquals(listOf(Format.HEX_UA), RootChargeCurrentCore.writeOrder(Format.HEX_UA, learned = true))
        assertEquals(listOf(Format.DECIMAL_UA), RootChargeCurrentCore.writeOrder(Format.DECIMAL_UA, learned = true))
    }

    @Test fun misparseValuesIdentifyTheKernelBase() {
        // A hex kernel reading the decimal string "1000000" stores 0x1000000.
        assertEquals(16_777_216L, RootChargeCurrentCore.hexMisparse(1_000_000))
        assertEquals(18_874_368L, RootChargeCurrentCore.hexMisparse(1_200_000))
        assertEquals(52_428_800L, RootChargeCurrentCore.hexMisparse(3_200_000))
        assertNull(RootChargeCurrentCore.hexMisparse(-1))
        // A decimal kernel reading the hex string "29810" (170000 µA) stores 29810.
        assertEquals(29_810L, RootChargeCurrentCore.decimalMisparseOfHex(170_000))
        // A hex string with a-f fails a decimal parser.
        assertNull(RootChargeCurrentCore.decimalMisparseOfHex(1_000_000))
        assertNull(RootChargeCurrentCore.decimalMisparseOfHex(-1))
    }

    @Test fun aZeroOrMisparsedReadBackTriggersTheOtherFormat() {
        // Hex control, decimal first: 0x1000000 read back, then hex succeeds.
        assertTrue(RootChargeCurrentCore.shouldTryNext(Format.DECIMAL_UA, 16_777_216L, 1_000_000))
        // Decimal control, hex first: parse error stored 0, then decimal succeeds.
        assertTrue(RootChargeCurrentCore.shouldTryNext(Format.HEX_UA, 0L, 1_000_000))
        // A write that was ignored (read-back equals previous) does not switch formats.
        assertFalse(RootChargeCurrentCore.shouldTryNext(Format.HEX_UA, 3_200_000L, 1_000_000))
        // A matching read-back is done.
        assertFalse(RootChargeCurrentCore.shouldTryNext(Format.DECIMAL_UA, 1_000_000L, 1_000_000))
        assertFalse(RootChargeCurrentCore.shouldTryNext(Format.HEX_UA, null, 1_000_000))
    }

    @Test fun restorePrefersTheFormatThatMatchedTheKernelsBehavior() {
        // Hex kernel: decimal first read 0x1000000, hex also failed -> restore with hex first.
        assertEquals(listOf(Format.HEX_UA, Format.DECIMAL_UA),
            RootChargeCurrentCore.restoreOrder(Format.HEX_UA, listOf(Format.DECIMAL_UA to 16_777_216L, Format.HEX_UA to 0L), 1_000_000))
        // Decimal kernel: hex first stored 0, decimal also failed -> restore with decimal first.
        assertEquals(listOf(Format.DECIMAL_UA, Format.HEX_UA),
            RootChargeCurrentCore.restoreOrder(Format.HEX_UA, listOf(Format.HEX_UA to 0L, Format.DECIMAL_UA to 0L), 1_000_000))
        // Decimal kernel whose hex string had only decimal digits: hex read back as decimal -> decimal first.
        assertEquals(listOf(Format.DECIMAL_UA, Format.HEX_UA),
            RootChargeCurrentCore.restoreOrder(Format.HEX_UA, listOf(Format.DECIMAL_UA to 0L, Format.HEX_UA to 29_810L), 170_000))
        // Decimal accepted a clamped value (not explained by hex) -> decimal first.
        assertEquals(listOf(Format.DECIMAL_UA, Format.HEX_UA),
            RootChargeCurrentCore.restoreOrder(Format.HEX_UA, listOf(Format.DECIMAL_UA to 2_000_000L, Format.HEX_UA to 0L), 1_000_000))
        // Learned format only tried once -> try it first, then the other as a fallback.
        assertEquals(listOf(Format.DECIMAL_UA, Format.HEX_UA),
            RootChargeCurrentCore.restoreOrder(Format.DECIMAL_UA, listOf(Format.DECIMAL_UA to 0L), 1_000_000))
    }

    @Test fun aMisparseIsRetriedEvenWhenItMatchesTheOldValue() {
        assertTrue(RootChargeCurrentCore.shouldTryNext(Format.HEX_UA, 29_810L, 170_000))
        // A clamped value that is neither the target nor a misparse does not switch formats.
        assertFalse(RootChargeCurrentCore.shouldTryNext(Format.DECIMAL_UA, 2_000_000L, 1_000_000))
    }

    @Test fun zeroIsNotRestoredAsThePreviousValue() {
        assertEquals(RootChargeCurrentCore.UNLIMITED_U32, RootChargeCurrentCore.restoreValue(0))
        assertEquals(RootChargeCurrentCore.UNLIMITED_U32, RootChargeCurrentCore.restoreValue(null))
        assertEquals(3_200_000L, RootChargeCurrentCore.restoreValue(3_200_000))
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
