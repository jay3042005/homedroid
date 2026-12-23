import json
import os
import shutil
import tempfile
import unittest

from hdlinux import startorder, units
from hdlinux.layout import Layout
from hdlinux.modules import Config, Jobs, Modules, check_storage_dir

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ASSETS = os.path.join(REPO, "app", "src", "main", "assets")


class ModulesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.layout = Layout(state=os.path.join(self.tmp, "state"), assets=ASSETS, units=os.path.join(self.tmp, "units"),
                             run=os.path.join(self.tmp, "run"))
        self.m = Modules(self.layout, Config(self.layout.config), Jobs())

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_storage_dir_checks(self):
        for bad in ("relative", "/", "/etc/x", "/usr", "/var/lib/pacman/x", self.layout.state + "/x", "/srv/../etc"):
            self.assertIsNotNone(check_storage_dir(bad, self.layout), bad)
        self.assertIsNone(check_storage_dir(os.path.join(self.tmp, "media"), self.layout))

    def test_shared_library_folder_reaches_every_app_and_its_unit(self):
        media = os.path.join(self.tmp, "media")
        jellyfin, qbit, adguard = self.m.app("jellyfin"), self.m.app("qbittorrent"), self.m.app("adguard")
        self.assertIsNotNone(self.m.set_storage_dir(adguard, media))  # no library folder
        self.assertIsNone(self.m.set_storage_dir(jellyfin, media))
        self.assertTrue(os.path.isdir(media))
        self.assertEqual(self.m.storage_dir(qbit), media)
        (spec,) = self.m.specs(jellyfin)
        self.assertIn(f"BindPaths={media}:/media", spec.unit)
        self.assertEqual(self.m.install_binds(jellyfin), [(media, "/media")])
        self.assertIsNone(self.m.set_storage_dir(qbit, None))
        self.assertIsNone(self.m.storage_dir(jellyfin))

    def test_image_app_storage_goes_to_its_bind(self):
        media = os.path.join(self.tmp, "books")
        abs_ = self.m.app("audiobookshelf")
        self.m.set_storage_dir(abs_, media)
        (spec,) = self.m.specs(abs_)
        self.assertIn(f'"{media}:/media"', spec.unit)

    def test_start_after_checks(self):
        ha = self.m.app("homeassistant")
        self.assertEqual(self.m.set_start_after(ha, ["homeassistant"]), "Home Assistant can't start after itself")
        self.assertEqual(self.m.set_start_after(ha, ["nope"]), "No module nope")
        self.assertIsNone(self.m.set_start_after(ha, ["mosquitto", "mosquitto"]))
        self.assertEqual(self.m.start_after("homeassistant"), ["mosquitto"])
        err = self.m.set_start_after(self.m.app("mosquitto"), ["homeassistant"])
        self.assertIn("already starts after", err)

    def test_units_wait_outside_their_text(self):
        (spec,) = self.m.specs(self.m.app("mosquitto"))
        self.assertIn(f"ExecStartPre=+{units.HOMEDROIDD} --wait-for mosquitto", spec.unit)


class PodmanStorageTest(unittest.TestCase):
    def test_overlayfs_kernel_needs_nothing(self):
        from hdlinux.modules import podman_storage_problem
        self.assertIsNone(podman_storage_problem("nodev\toverlay\next4\n"))

    def test_no_overlayfs_without_fuse_config_says_what_to_do(self):
        from hdlinux.modules import podman_storage_problem
        with tempfile.TemporaryDirectory() as tmp:
            conf = os.path.join(tmp, "storage.conf")
            msg = podman_storage_problem("ext4\n", (conf,))
            self.assertIn("fuse-overlayfs", msg)
            with open(conf, "w") as fh:
                fh.write('[storage]\ndriver = "overlay"\n[storage.options.overlay]\nmount_program = "/usr/bin/fuse-overlayfs"\n')
            result = podman_storage_problem("ext4\n", (conf,))
            self.assertTrue(result is None or "not installed" in result)


class StartOrderTest(unittest.TestCase):
    def test_waits_skip_inactive_but_follow_through(self):
        edges = {"a": ["b"], "b": ["c"], "c": []}
        self.assertEqual(startorder.waits(edges, {"a": ["a"], "c": ["c-1", "c-2"]}, {"a": 1, "b": 2, "c": 3}), {"a": [3]})

    def test_effective_drops_an_edge_that_closes_a_cycle(self):
        out = startorder.effective({"a": ["b"]}, {"b": ["a"]}, {"a", "b"})
        self.assertIsNone(startorder.find_cycle(out))

    def test_wait_for_reads_the_file_and_gives_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = os.path.join(tmp, "w.json")
            startorder.write_waits(f, {"x": [1]})
            self.assertEqual(startorder.wait_for("x", f, timeout=0.2), 0)
            self.assertEqual(startorder.wait_for("missing", os.path.join(tmp, "none.json")), 0)
            with open(f) as fh:
                self.assertEqual(json.load(fh), {"x": [1]})


if __name__ == "__main__":
    unittest.main()
