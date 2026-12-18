package dev.homedroid

/**
 * The GitHub repository this build takes its updates from: app updates ([Updater]) and the
 * on-phone AI runtime ([LlamaRuntime]), both published as assets of that repository's releases.
 * A build from a fork points here at the fork, so the phone follows the fork's releases, which
 * are signed with the fork's own key.
 */
object UpdateSource {
    const val REPO = "jay3042005/homedroid"
}
