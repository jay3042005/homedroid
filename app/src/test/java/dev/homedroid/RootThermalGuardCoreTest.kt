package dev.homedroid

import dev.homedroid.RootThermalGuardCore.Action
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.fail
import org.junit.Test

class RootThermalGuardCoreTest {
    private fun invalid(posted: String, current: String = "{}"): String = try {
        RootThermalGuardCore.parse(JSONObject(posted), JSONObject(current)); fail(posted); ""
    } catch (e: RootCore.Invalid) { e.code }

    @Test fun settingsAreValidated() {
        val d = RootThermalGuardCore.parse(JSONObject(), JSONObject())
        assertEquals(45, d.getInt("high")); assertEquals(40, d.getInt("low")); assertEquals(0, d.getJSONArray("modules").length())
        val s = RootThermalGuardCore.parse(JSONObject("{\"high\":42,\"low\":38,\"modules\":[\"jellyfin\",\"ollama\",\"jellyfin\"]}"), JSONObject())
        assertEquals(42, s.getInt("high")); assertEquals(38, s.getInt("low"))
        assertEquals(listOf("jellyfin", "ollama"), (0 until 2).map { s.getJSONArray("modules").getString(it) })
        assertEquals("invalid_temp", invalid("{\"high\":70}"))
        assertEquals("invalid_temp", invalid("{\"low\":20.5}"))
        assertEquals("invalid_band", invalid("{\"high\":42,\"low\":41}"))
        assertEquals("invalid_band", invalid("{\"low\":44}"))
        assertEquals("invalid_modules", invalid("{\"modules\":\"jellyfin\"}"))
        assertEquals("invalid_modules", invalid("{\"modules\":[\"Bad Id\"]}"))
    }

    @Test fun lenientNeverThrows() {
        val s = RootThermalGuardCore.lenient(JSONObject("{\"high\":99,\"low\":44,\"modules\":[\"ok\",\"../x\",3]}"))
        assertEquals(45, s.high); assertEquals(40, s.low); assertEquals(listOf("ok"), s.modules)
        val t = RootThermalGuardCore.lenient(JSONObject("{\"high\":40,\"low\":39}"))
        assertEquals(40, t.high); assertEquals(35, t.low)
    }

    @Test fun pausesAboveHighAndResumesAtLow() {
        val s = RootThermalGuardCore.Settings(45, 40, listOf("jellyfin"))
        assertEquals(Action.PAUSE, RootThermalGuardCore.decide(45.0, false, s))
        assertNull(RootThermalGuardCore.decide(44.9, false, s))
        assertNull(RootThermalGuardCore.decide(45.5, true, s))
        assertNull(RootThermalGuardCore.decide(42.0, true, s))
        assertEquals(Action.RESUME, RootThermalGuardCore.decide(40.0, true, s))
        // No reading: let the modules run.
        assertEquals(Action.RESUME, RootThermalGuardCore.decide(null, true, s))
        assertNull(RootThermalGuardCore.decide(null, false, s))
        // Nothing chosen: nothing to pause.
        assertNull(RootThermalGuardCore.decide(50.0, false, s.copy(modules = emptyList())))
    }

    @Test fun holdsOnlyInstalledModules() {
        assertEquals(setOf("jellyfin"), RootThermalGuardCore.toHold(listOf("jellyfin", "gone"), listOf("jellyfin", "immich")).toSet())
    }

    @Test fun batteryTenthsBecomeCelsius() {
        assertEquals(41.5, RootThermalGuardCore.celsius(415)!!, 0.001)
        assertNull(RootThermalGuardCore.celsius(0))
        assertNull(RootThermalGuardCore.celsius(2000))
    }

    @Test fun statusListsModulesAndPaused() {
        val s = RootThermalGuardCore.statusJson(RootThermalGuardCore.DEFAULT, 41.24, listOf("jellyfin"), 3_000, listOf("jellyfin" to "Jellyfin"))
        assertEquals(41.2, s.getDouble("tempC"), 0.001)
        assertEquals("jellyfin", s.getJSONArray("paused").getString(0))
        assertEquals("Jellyfin", s.getJSONArray("modules").getJSONObject(0).getString("name"))
        assertEquals(3, s.getLong("since"))
        assertEquals(true, RootThermalGuardCore.statusJson(RootThermalGuardCore.DEFAULT, null, emptyList(), 0, emptyList()).isNull("tempC"))
    }
}
