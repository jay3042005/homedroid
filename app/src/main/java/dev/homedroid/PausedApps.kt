package dev.homedroid

import java.util.concurrent.ConcurrentHashMap

/**
 * Installed apps whose services are held stopped while a job (update, clear data) replaces their
 * files. They stay installed throughout: the install marker is never removed, so the module keeps
 * its card, and an app killed by Android half way still comes back as installed. The supervisor
 * skips these ids when it starts.
 */
object PausedApps {
    private val ids: MutableSet<String> = ConcurrentHashMap.newKeySet()
    /** Apps held stopped by a lasting condition (the root thermal guard), by the key of whoever holds them. */
    private val held = ConcurrentHashMap<String, Set<String>>()

    fun snapshot(): Set<String> = ids.toSet() + held.values.flatten()

    fun contains(id: String) = id in ids || held.values.any { id in it }

    /** Holds [appIds] stopped under [key] until [release]; replaces what [key] held before. Returns whether that changed anything. */
    fun hold(key: String, appIds: Collection<String>): Boolean {
        val next = appIds.toSet()
        val before = if (next.isEmpty()) held.remove(key) else held.put(key, next)
        return (before ?: emptySet<String>()) != next
    }

    /** Lets go of what [key] held. Returns whether it held anything. */
    fun release(key: String): Boolean = held.remove(key)?.isNotEmpty() == true

    fun heldBy(key: String): Set<String> = held[key] ?: emptySet()

    /** Holds [appIds] stopped while [block] runs, and releases them however it ends. */
    fun <T> during(appIds: Collection<String>, block: () -> T): T {
        val added = appIds.filter(ids::add)
        try {
            return block()
        } finally {
            ids.removeAll(added.toSet())
        }
    }
}
