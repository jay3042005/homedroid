package dev.homedroid

import dev.homedroid.RootWifiWatchdogCore.Health
import dev.homedroid.RootWifiWatchdogCore.State
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test

class RootWifiWatchdogCoreTest {
    private val s = RootWifiWatchdogCore.DEFAULT

    private fun invalid(posted: String): String = try {
        RootWifiWatchdogCore.parse(JSONObject(posted), JSONObject()); fail(posted); ""
    } catch (e: RootCore.Invalid) { e.code }

    @Test fun settingsAreValidated() {
        val d = RootWifiWatchdogCore.parse(JSONObject(), JSONObject())
        assertEquals(3, d.getInt("failures")); assertEquals("", d.getString("target")); assertEquals("wlan0", d.getString("iface"))
        val p = RootWifiWatchdogCore.parse(JSONObject("{\"failures\":5,\"target\":\" 1.1.1.1 \"}"), JSONObject("{\"iface\":\"wlan1\"}"))
        assertEquals(5, p.getInt("failures")); assertEquals("1.1.1.1", p.getString("target")); assertEquals("wlan1", p.getString("iface"))
        assertEquals("invalid_failures", invalid("{\"failures\":1}"))
        assertEquals("invalid_failures", invalid("{\"failures\":2.5}"))
        assertEquals("invalid_target", invalid("{\"target\":\"router.lan\"}"))
        assertEquals("invalid_target", invalid("{\"target\":\"1.2.3.256\"}"))
        assertEquals("invalid_iface", invalid("{\"iface\":\"wlan0; reboot\"}"))
        assertEquals(RootWifiWatchdogCore.DEFAULT, RootWifiWatchdogCore.lenient(JSONObject("{\"failures\":99,\"target\":\"x\",\"iface\":\"a b\"}")))
    }

    @Test fun readsAddressAndGatewayForTheInterface() {
        val out = """
            HD_WW_WIFI 1
            HD_WW_ADDR 34: wlan0    inet 192.168.1.23/24 brd 192.168.1.255 scope global wlan0\       valid_lft forever
            HD_WW_ROUTE default via 10.0.0.1 dev rmnet0 table rmnet0 proto static
            HD_WW_ROUTE 192.168.1.0/24 dev wlan0 table wlan0 proto static scope link
            HD_WW_ROUTE default via 192.168.1.1 dev wlan0 table wlan0 proto static
        """.trimIndent()
        val p = RootWifiWatchdogCore.parseProbe(out, "wlan0")
        assertEquals(true, p.wifiOn); assertEquals("192.168.1.23", p.address); assertEquals("192.168.1.1", p.gateway)
        assertNull(RootWifiWatchdogCore.preHealth(p, s))
        assertEquals("192.168.1.1", RootWifiWatchdogCore.pingTarget(p, s))
        assertEquals("8.8.8.8", RootWifiWatchdogCore.pingTarget(p, s.copy(target = "8.8.8.8")))
    }

    @Test fun whatTheProbeAloneDecides() {
        assertEquals(Health.WIFI_OFF, RootWifiWatchdogCore.preHealth(RootWifiWatchdogCore.parseProbe("HD_WW_WIFI 0", "wlan0"), s))
        assertEquals(Health.NO_ADDRESS, RootWifiWatchdogCore.preHealth(RootWifiWatchdogCore.parseProbe("HD_WW_WIFI 1", "wlan0"), s))
        val noGw = RootWifiWatchdogCore.parseProbe("HD_WW_WIFI 1\nHD_WW_ADDR 3: wlan0 inet 10.1.1.2/24 scope global wlan0", "wlan0")
        assertEquals(Health.NO_GATEWAY, RootWifiWatchdogCore.preHealth(noGw, s))
        assertNull(RootWifiWatchdogCore.preHealth(noGw, s.copy(target = "1.1.1.1")))
        // An unknown setting is not "off": the check goes on.
        assertNull(RootWifiWatchdogCore.parseProbe("HD_WW_WIFI null", "wlan0").wifiOn)
    }

    @Test fun pingOrArpAnswerCountsAsUp() {
        assertTrue(RootWifiWatchdogCore.reachable("HD_WW_PING 0\nHD_WW_NEIGH "))
        assertTrue(RootWifiWatchdogCore.reachable("HD_WW_PING 1\nHD_WW_NEIGH 192.168.1.1 lladdr aa:bb:cc:dd:ee:ff REACHABLE"))
        assertFalse(RootWifiWatchdogCore.reachable("HD_WW_PING 1\nHD_WW_NEIGH 192.168.1.1 FAILED"))
        assertFalse(RootWifiWatchdogCore.reachable("HD_WW_PING 2"))
        val script = RootWifiWatchdogCore.pingScript("wlan0", "192.168.1.1", "192.168.1.1")
        assertTrue(script.startsWith("ping -c 1 -W 2 -I 'wlan0' '192.168.1.1'"))
        assertTrue("ip neigh show '192.168.1.1' dev 'wlan0'" in script)
    }

    @Test fun restartsAfterFailuresInARowThenBacksOff() {
        var st = State()
        var r: Pair<State, Boolean>
        r = RootWifiWatchdogCore.step(st, Health.UNREACHABLE, 1_000, s); st = r.first; assertFalse(r.second)
        r = RootWifiWatchdogCore.step(st, Health.UNREACHABLE, 2_000, s); st = r.first; assertFalse(r.second)
        r = RootWifiWatchdogCore.step(st, Health.NO_ADDRESS, 3_000, s); st = r.first; assertTrue(r.second)
        assertEquals(1, st.restarts); assertEquals(0, st.failures); assertEquals(3_000 + 300_000L, st.nextAllowedAt)
        // Still down: waits for the back-off before the next restart.
        repeat(3) { r = RootWifiWatchdogCore.step(st, Health.UNREACHABLE, 10_000, s); st = r.first; assertFalse(r.second) }
        r = RootWifiWatchdogCore.step(st, Health.UNREACHABLE, 303_000, s); st = r.first; assertTrue(r.second)
        assertEquals(2, st.restarts); assertEquals(303_000 + 600_000L, st.nextAllowedAt)
        // A good check resets everything.
        assertEquals(State(), RootWifiWatchdogCore.step(st, Health.UP, 400_000, s).first)
    }

    @Test fun wifiSwitchedOffIsLeftAlone() {
        val (st, restart) = RootWifiWatchdogCore.step(State(failures = 2), Health.WIFI_OFF, 1, s)
        assertFalse(restart); assertEquals(0, st.failures)
    }

    @Test fun backoffDoublesUpToAnHour() {
        assertEquals(300L, RootWifiWatchdogCore.backoffS(1))
        assertEquals(600L, RootWifiWatchdogCore.backoffS(2))
        assertEquals(2400L, RootWifiWatchdogCore.backoffS(4))
        assertEquals(3600L, RootWifiWatchdogCore.backoffS(9))
    }

    @Test fun restartTurnsWifiBackOnInTheSameScript() {
        val lines = RootWifiWatchdogCore.restartScript().lines()
        assertTrue(lines.first().contains("disabled")); assertTrue(lines[2].contains("enabled"))
        assertTrue(RootWifiWatchdogCore.restarted("x\nHD_WW_RESTARTED\n"))
        assertFalse(RootWifiWatchdogCore.restarted(""))
    }
}
