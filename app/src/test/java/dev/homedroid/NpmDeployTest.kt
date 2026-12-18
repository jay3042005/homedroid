package dev.homedroid

import com.sun.net.httpserver.HttpServer
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Assume.assumeTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.net.InetSocketAddress
import java.security.MessageDigest
import java.util.Base64

class NpmDeployTest {
    @get:Rule val tmp = TemporaryFolder()

    // --- settings -------------------------------------------------------------------------

    @Test fun acceptsNpmPackageNames() {
        for (ok in listOf("9router", "express", "@scope/name", "@a-b/c.d_e~f", "a".repeat(214))) assertTrue(ok, NpmDeploy.validName(ok))
        for (bad in listOf("", "Express", "../x", "a b", "@scope", "@scope/", "/x", "x;rm -rf /", "a\nb", ".hidden", "_under", "a".repeat(215)))
            assertFalse(bad, NpmDeploy.validName(bad))
    }

    @Test fun acceptsVersionsRangesAndTags() {
        for (ok in listOf("latest", "next", "0.6.3", "^1.2", "~1.2.3", ">=1 <2", "1.x", "*", "1.0.0-beta.1", "1 || 2")) assertTrue(ok, NpmDeploy.validSpec(ok))
        for (bad in listOf("", " ", "1;id", "\$(id)", "`id`", "a\"b", "1\n2", "x".repeat(65))) assertFalse(bad, NpmDeploy.validSpec(bad))
    }

    @Test fun recognisesPublishedVersions() {
        for (ok in listOf("0.6.3", "10.20.30", "1.0.0-rc.1", "1.0.0+build.5")) assertTrue(ok, NpmDeploy.isVersion(ok))
        for (bad in listOf("", "1.0", "v1.0.0", "latest", "1.0.0\n", "9f3c2a1d4b5e6f708192a3b4c5d6e7f809102b3c")) assertFalse(bad, NpmDeploy.isVersion(bad))
    }

    // --- default start command ------------------------------------------------------------

    @Test fun startsThePackagesCommand() {
        assertEquals("exec node 'node_modules/9router/cli.js'", NpmDeploy.defaultStart("9router", JSONObject("""{"bin":{"9router":"cli.js"}}""")))
        assertEquals("exec node 'node_modules/tool/bin/run.js'", NpmDeploy.defaultStart("tool", JSONObject("""{"bin":"./bin/run.js"}""")))
        // The command named like the package wins; otherwise the first by name, so it's stable.
        assertEquals("exec node 'node_modules/@s/web/b.js'",
            NpmDeploy.defaultStart("@s/web", JSONObject("""{"bin":{"zz":"z.js","web":"b.js","aa":"a.js"}}""")))
        assertEquals("exec node 'node_modules/multi/a.js'", NpmDeploy.defaultStart("multi", JSONObject("""{"bin":{"zz":"z.js","aa":"a.js"}}""")))
    }

    @Test fun fallsBackToNpmStartThenTheMainFile() {
        assertEquals("cd 'node_modules/site' && exec npm start", NpmDeploy.defaultStart("site", JSONObject("""{"scripts":{"start":"node server.js"}}""")))
        assertEquals("exec node 'node_modules/lib'", NpmDeploy.defaultStart("lib", JSONObject("""{"main":"index.js"}""")))
        assertEquals("exec node 'node_modules/lib'", NpmDeploy.defaultStart("lib", null))
    }

    @Test fun neverStartsAFileOutsideThePackage() {
        for (bin in listOf("../../etc/x.js", "/bin/sh", "a/../../b.js", ""))
            assertEquals(bin, "exec node 'node_modules/p'", NpmDeploy.defaultStart("p", JSONObject().put("bin", bin)))
        // Quotes in a file name stay inside the quoted word.
        assertEquals("exec node 'node_modules/p/it'\\''s.js'", NpmDeploy.defaultStart("p", JSONObject().put("bin", "it's.js")))
    }

    // --- the real scripts, against a registry on this machine ------------------------------

    private fun sh(dir: File, env: Map<String, String>, script: String): Pair<Int, String> {
        val pb = ProcessBuilder("sh", "-euc", script).directory(dir).redirectErrorStream(true)
        pb.environment().putAll(env)
        val p = pb.start()
        val out = p.inputStream.bufferedReader().readText()
        return p.waitFor() to out
    }

    private fun npmAvailable() = runCatching { sh(tmp.root, emptyMap(), "npm --version >/dev/null && node --version >/dev/null").first == 0 }.getOrDefault(false)

    /** A tarball of package "demo" at [version] whose command prints its version and $PORT. */
    private fun tarball(version: String): ByteArray {
        val dir = tmp.newFolder("pack-$version")
        val pkg = File(dir, "package").apply { mkdirs() }
        File(pkg, "package.json").writeText("""{"name":"demo","version":"$version","bin":{"demo":"cli.js"}}""")
        File(pkg, "cli.js").writeText("#!/usr/bin/env node\nconsole.log('demo $version on ' + process.env.PORT)\n")
        val (rc, out) = sh(dir, emptyMap(), "tar czf demo.tgz package")
        assertEquals(out, 0, rc)
        return File(dir, "demo.tgz").readBytes()
    }

    /** Serves "demo" 1.0.0 and 1.1.0 the way registry.npmjs.org does; returns its address. */
    private fun registry(): String {
        val tgz = listOf("1.0.0", "1.1.0").associateWith(::tarball)
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val base = "http://127.0.0.1:${server.address.port}"
        val versions = JSONObject()
        for ((v, bytes) in tgz) {
            val sha1 = MessageDigest.getInstance("SHA-1").digest(bytes).joinToString("") { "%02x".format(it) }
            val sha512 = Base64.getEncoder().encodeToString(MessageDigest.getInstance("SHA-512").digest(bytes))
            versions.put(v, JSONObject().put("name", "demo").put("version", v).put("bin", JSONObject().put("demo", "cli.js"))
                .put("dist", JSONObject().put("tarball", "$base/demo/-/demo-$v.tgz").put("shasum", sha1).put("integrity", "sha512-$sha512")))
        }
        val doc = JSONObject().put("name", "demo").put("dist-tags", JSONObject().put("latest", "1.1.0")).put("versions", versions).toString().toByteArray()
        server.createContext("/") { ex ->
            val path = ex.requestURI.path
            val body = when {
                path == "/demo" -> doc
                path.startsWith("/demo/-/demo-") -> tgz[path.removePrefix("/demo/-/demo-").removeSuffix(".tgz")]
                else -> null
            }
            ex.sendResponseHeaders(if (body == null) 404 else 200, body?.size?.toLong() ?: -1)
            body?.let { ex.responseBody.write(it) }
            ex.close()
        }
        server.start()
        return "$base/"
    }

    private fun env(registry: String, version: String) = mapOf(
        "HOME" to tmp.root.resolve("home").apply { mkdirs() }.path,
        "npm_config_registry" to registry, "npm_config_cache" to tmp.root.resolve("cache").path,
        "npm_config_update_notifier" to "false", "PKG" to "demo", "VERSION" to version, "PORT" to "3123",
    )

    @Test fun installsTheVersionAskedForAndUpdatesToNewerOnes() {
        assumeTrue(npmAvailable())
        val reg = registry()
        val dir = tmp.newFolder("srv").resolve("app")
        val install = "dir=${dir.path}\n" + NpmDeploy.installScript() + "\necho \"version=\$v\""

        val (rc, out) = sh(tmp.root, env(reg, "1.0.0"), install)
        assertEquals(out, 0, rc)
        assertTrue(out, out.contains("version=1.0.0"))
        assertTrue(File(dir, "node_modules/demo/cli.js").isFile)
        assertTrue("a project file holds the install", File(dir, "package.json").isFile)

        // What auto-deploy compares with the installed version.
        assertEquals("1.1.0", sh(tmp.root, env(reg, "latest"), NpmDeploy.latestScript()).second.trim())
        assertEquals("1.1.0", sh(tmp.root, env(reg, "^1.0.0"), NpmDeploy.latestScript()).second.trim())
        assertEquals("1.0.0", sh(tmp.root, env(reg, "~1.0.0"), NpmDeploy.latestScript()).second.trim())
        assertNotEquals(0, sh(tmp.root, env(reg, "^2.0.0"), NpmDeploy.latestScript()).first)

        val (rc2, out2) = sh(tmp.root, env(reg, "latest"), install)
        assertEquals(out2, 0, rc2)
        assertTrue(out2, out2.contains("version=1.1.0"))

        // The default start command runs the package's own command with the deployment's port.
        val start = NpmDeploy.defaultStart("demo", JSONObject(File(dir, "node_modules/demo/package.json").readText()))
        val (rc3, out3) = sh(dir, env(reg, "latest"), start)
        assertEquals(out3, 0, rc3)
        assertEquals("demo 1.1.0 on 3123", out3.trim())
    }

    @Test fun aMissingVersionFailsTheBuild() {
        assumeTrue(npmAvailable())
        val reg = registry()
        val dir = tmp.newFolder("srv2").resolve("app")
        val (rc, _) = sh(tmp.root, env(reg, "9.9.9"), "dir=${dir.path}\n" + NpmDeploy.installScript())
        assertNotEquals(0, rc)
    }
}
