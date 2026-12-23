"""The Minecraft module's settings, plugins and Paper versions, on a temporary Alpine folder."""
import io
import json
import os
import tempfile
import unittest

from hdlinux import minecraft as mc
from tests.test_areas import Server

SHA = "a" * 64
BUILD = json.dumps({"id": 12, "downloads": {"server:default": {"url": f"https://fill-data.papermc.io/v1/objects/{SHA}/paper-1.21.4-12.jar",
                                                               "checksums": {"sha256": SHA}}}})


class CoreTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()

    def test_versions(self):
        self.assertEqual(mc.parse_project_versions(json.dumps({"versions": {"1.21": ["1.21.4", "1.21"], "1.16": ["1.16.5"], "26": ["26.1"]}})),
                         ["26.1", "1.21.4", "1.21"])
        b = mc.parse_build("1.21.4", 21, BUILD)
        self.assertEqual((b["stamp"], b["javaPackage"]), ("1.21.4-12", "openjdk21-jre-headless"))
        with self.assertRaises(ValueError):
            mc.parse_build("1.21.4", 21, BUILD.replace("fill-data.papermc.io", "evil.example"))
        import subprocess
        r = subprocess.run(["sh", "-n"], input=mc.install_script(b), text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_settings_keep_other_lines(self):
        d = mc.mc_dir(self.root)
        os.makedirs(d)
        with open(os.path.join(d, "server.properties"), "w") as f:
            f.write("# comment\nmotd=Old\nlevel-seed=42\n")
        st = mc.apply(self.root, None, mc.parse_patch({"acceptEula": True, "motd": "My\nserver", "performanceProfile": "low-ram"}))
        self.assertTrue(st["eula"])
        self.assertEqual((st["motd"], st["viewDistance"], st["allowNether"], st["performanceProfile"]), ("My server", 4, False, "low-ram"))
        text = open(os.path.join(d, "server.properties")).read()
        self.assertIn("# comment\nmotd=My server\nlevel-seed=42\n", text)
        st = mc.apply(self.root, None, mc.parse_patch({"viewDistance": 6, "simulationDistance": 4, "allowNether": True,
                                                       "networkCompressionThreshold": 256, "gcProfile": "default", "entityDensity": "default"}))
        self.assertEqual(st["performanceProfile"], "balanced")
        self.assertIn("monsters: 70", open(os.path.join(d, "bukkit.yml")).read())
        self.assertIn("world-settings:\n  default:\n    entity-activation-range:", open(os.path.join(d, "spigot.yml")).read())
        for bad in ({"viewDistance": 20}, {"memoryMb": "x"}, {"resourcePack": "ftp://x"}, {"gcProfile": "x"}):
            with self.assertRaises(ValueError):
                mc.apply(self.root, None, mc.parse_patch(bad))
        with self.assertRaises(ValueError):
            mc.apply(self.root, None, mc.parse_patch({"memoryMb": 100}))
        self.assertEqual(mc.estimate_load(mc.state(self.root), True)["tips"], ["nether", "viewDistance"])

    def test_plugins(self):
        p = mc.save_plugin(self.root, None, "Essentials.jar", io.BytesIO(b"PK\x03\x04rest"), 8)
        self.assertEqual(p, {"name": "Essentials.jar", "enabled": True, "sizeBytes": 8})
        with self.assertRaises(ValueError):
            mc.save_plugin(self.root, None, "x.jar", io.BytesIO(b"nope"), 4)
        with self.assertRaises(ValueError):
            mc.check_plugin_name("../evil.jar")
        mc.toggle_plugin(self.root, None, "Essentials.jar", False)
        self.assertEqual(mc.list_plugins(self.root)[0]["enabled"], False)
        self.assertEqual(mc.delete_plugin(self.root, None, "Essentials.jar")["enabled"], False)
        self.assertEqual(mc.list_plugins(self.root), [])


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.s = Server()

    def tearDown(self):
        self.s.close()

    def test_not_installed_then_installed(self):
        s = self.s
        self.assertEqual(s.req("GET", "/api/modules/minecraft/server")[0], 404)
        app = s.modules.app("minecraft")
        s.modules.is_installed = lambda a: a.id == "minecraft"
        st, _, body = s.req("POST", "/api/modules/minecraft/server", {"acceptEula": True, "players": 8})
        self.assertEqual(st, 200, body)
        o = json.loads(body)
        self.assertEqual((o["eula"], o["players"], o["restart"]), (True, 8, False))
        st, _, body = s.req("POST", "/api/modules/minecraft/plugin/upload?name=a.jar", raw=b"PK\x03\x04data")
        self.assertEqual(st, 200, body)
        self.assertEqual(json.loads(body)["plugins"][0]["name"], "a.jar")
        self.assertEqual(s.req("POST", "/api/modules/minecraft/version", {"version": "1.8"})[0], 400)
        self.assertIsNotNone(app)


if __name__ == "__main__":
    unittest.main()
