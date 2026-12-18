package dev.homedroid

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class RootUpdatesCoreTest {
    @Test fun scriptStagesTheApkAndNamesHomedroidAsInstaller() {
        val s = RootUpdatesCore.installScript("/data/user/0/dev.homedroid/cache/update.apk", "dev.homedroid")
        assertTrue(s.contains("cat '/data/user/0/dev.homedroid/cache/update.apk' > '/data/local/tmp/homedroid-update.apk'"))
        assertTrue(s.contains("pm install -r -i 'dev.homedroid' --user 0 '/data/local/tmp/homedroid-update.apk'"))
        assertTrue(s.contains("nohup pm install"))
        assertTrue(s.contains("chmod 644"))
    }

    @Test fun pathsAreQuoted() {
        val s = RootUpdatesCore.installScript("/x/it's here.apk", "dev.homedroid")
        assertTrue(s.contains("cat '/x/it'\\''s here.apk'"))
    }

    @Test(expected = IllegalArgumentException::class)
    fun refusesAnOddPackageName() {
        RootUpdatesCore.installScript("/x.apk", "dev.x; reboot")
    }

    @Test fun successIsRecognised() {
        assertNull(RootUpdatesCore.installError("HD_RU_RESULT Performing Streamed Install Success "))
        assertNull(RootUpdatesCore.installError("HD_RU_RESULT Success"))
    }

    @Test fun failuresAreReported() {
        assertEquals(
            "pm install failed: Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: Package dev.homedroid signatures do not match]",
            RootUpdatesCore.installError("HD_RU_RESULT Performing Streamed Install Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: Package dev.homedroid signatures do not match] "),
        )
        assertEquals("Couldn't copy the update for pm", RootUpdatesCore.installError("HD_RU_COPY_FAILED"))
        assertEquals("pm gave no answer", RootUpdatesCore.installError(""))
        assertEquals("pm install failed: Error: unknown option", RootUpdatesCore.installError("HD_RU_RESULT Error: unknown option"))
    }

    @Test fun successMustBeAWord() {
        assertFalse(RootUpdatesCore.installError("HD_RU_RESULT Unsuccessful") == null)
    }

    @Test fun probe() {
        assertTrue(RootUpdatesCore.pmFound("HD_RU_PM"))
        assertFalse(RootUpdatesCore.pmFound(""))
    }
}
