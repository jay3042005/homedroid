package dev.homedroid

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class PausedAppsTest {
    @Test fun holdsAppsOnlyWhileTheJobRuns() {
        val seen = PausedApps.during(listOf("jellyfin", "immich")) { PausedApps.snapshot() }
        assertEquals(setOf("jellyfin", "immich"), seen)
        assertTrue(PausedApps.snapshot().isEmpty())
    }

    @Test fun releasesAppsWhenTheJobFails() {
        try {
            PausedApps.during(listOf("n8n")) { throw IllegalStateException("pull failed") }
        } catch (_: IllegalStateException) {
        }
        assertFalse(PausedApps.contains("n8n"))
    }

    @Test fun anInnerJobDoesNotReleaseAnOuterOne() {
        PausedApps.during(listOf("adguard")) {
            PausedApps.during(listOf("adguard", "syncthing")) { }
            assertTrue(PausedApps.contains("adguard"))
            assertFalse(PausedApps.contains("syncthing"))
        }
        assertFalse(PausedApps.contains("adguard"))
    }

    @Test fun aHoldLastsUntilReleasedAndOutlivesAJob() {
        assertTrue(PausedApps.hold("heat", listOf("jellyfin", "ollama")))
        assertFalse(PausedApps.hold("heat", listOf("ollama", "jellyfin")))
        assertTrue(PausedApps.contains("jellyfin"))
        // An update of a held app ends without starting it.
        PausedApps.during(listOf("jellyfin")) { }
        assertTrue(PausedApps.contains("jellyfin"))
        assertEquals(setOf("jellyfin", "ollama"), PausedApps.snapshot())
        assertTrue(PausedApps.hold("heat", listOf("ollama")))
        assertFalse(PausedApps.contains("jellyfin"))
        assertEquals(setOf("ollama"), PausedApps.heldBy("heat"))
        assertTrue(PausedApps.release("heat"))
        assertFalse(PausedApps.release("heat"))
        assertTrue(PausedApps.snapshot().isEmpty())
        assertFalse(PausedApps.hold("heat", emptyList()))
        assertTrue(PausedApps.heldBy("heat").isEmpty())
    }
}
