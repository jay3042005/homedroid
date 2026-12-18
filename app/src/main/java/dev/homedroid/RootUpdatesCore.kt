package dev.homedroid

/**
 * Pure logic for the "Install updates as root" feature ([RootUpdates]): the script that hands a
 * verified update APK to `pm install` as root, so Android never asks for a tap, and how its
 * output is read. No Android imports, so it is tested on the JVM.
 */
object RootUpdatesCore {
    /** Where the APK is copied first: system_server can read it there, which it can't in the app's cache. */
    const val STAGED = "/data/local/tmp/homedroid-update.apk"
    const val INSTALL_TIMEOUT_MS = 180_000L

    private const val COPY_FAILED = "HD_RU_COPY_FAILED"
    private const val RESULT = "HD_RU_RESULT"

    /**
     * Copies [apk] to [STAGED] and installs it over [pkg] with `pm install -r`, naming [pkg] as the
     * installer of record (`-i`), so later updates through Android's own installer don't ask either.
     * `nohup` keeps pm going if Android stops Homedroid while it replaces the package.
     */
    fun installScript(apk: String, pkg: String): String {
        require(RootKeepAliveCore.validPackage(pkg)) { "Unexpected package name" }
        val t = RootCore.quote(STAGED)
        return """
            |rm -f $t
            |if ! cat ${RootCore.quote(apk)} > $t 2>/dev/null; then rm -f $t; echo $COPY_FAILED; exit 0; fi
            |chmod 644 $t
            |out=${'$'}(nohup pm install -r -i ${RootCore.quote(pkg)} --user 0 $t 2>&1 </dev/null)
            |rm -f $t
            |echo "$RESULT ${'$'}out" | tr '\n' ' '
            |echo
        """.trimMargin()
    }

    /** null when pm reported Success, otherwise why the install failed. */
    fun installError(output: String): String? {
        if (COPY_FAILED in output) return "Couldn't copy the update for pm"
        val line = output.lineSequence().firstOrNull { it.startsWith(RESULT) }?.removePrefix(RESULT)?.trim()
            ?: return "pm gave no answer"
        if (Regex("""(^|\s)Success(\s|$)""").containsMatchIn(line)) return null
        val failure = Regex("""Failure \[[^\]]*\]""").find(line)?.value
        return "pm install failed: " + (failure ?: line.ifEmpty { "no output" }).take(200)
    }

    /** Checks that pm is there before the feature reports itself on. */
    const val PROBE = "command -v pm >/dev/null 2>&1 && echo HD_RU_PM"
    fun pmFound(output: String) = "HD_RU_PM" in output
}
