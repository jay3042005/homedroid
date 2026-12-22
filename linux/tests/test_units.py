import os
import unittest

from hdlinux import catalog, units
from hdlinux.layout import Layout

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
APPS = os.path.join(REPO, "app", "src", "main", "assets", "apps.json")
LAYOUT = Layout(state="/var/lib/homedroid", assets="/usr/share/homedroid/assets", units="/run/systemd/system")


class QuoteTest(unittest.TestCase):
    def test_specifiers_and_variables_are_escaped(self):
        self.assertEqual(units.systemd_quote('a "b" $X %n'), '"a \\"b\\" $$X %%n"')

    def test_newlines_and_backslashes(self):
        self.assertEqual(units.systemd_quote("a\\b\nc"), '"a\\\\b\\nc"')

    def test_env_file_keeps_newlines_quoted(self):
        text = units.env_file_systemd({"A": 'x"y$z\nw'})
        self.assertEqual(text, 'A="x\\"y\\$z\nw"\n')

    def test_podman_env_file_refuses_newlines(self):
        with self.assertRaises(ValueError):
            units.env_file_podman({"A": "x\ny"})

    def test_bad_env_name(self):
        with self.assertRaises(ValueError):
            units.env_file_systemd({"A-B": "x"})

    def test_unit_name(self):
        self.assertEqual(units.unit_name("immich-postgres"), "homedroid-mod-immich-postgres.service")
        with self.assertRaises(ValueError):
            units.unit_name("../x y")


class CatalogUnitsTest(unittest.TestCase):
    """Every module in the app's own catalog turns into units without error."""

    @classmethod
    def setUpClass(cls):
        cls.apps = catalog.load(APPS)

    def test_catalog_parses(self):
        self.assertGreater(len(self.apps), 10)
        ids = [a.id for a in self.apps]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_app_has_units(self):
        for app in self.apps:
            with self.subTest(app=app.id):
                specs = units.specs(app, LAYOUT, secret="s3cret-value")
                self.assertEqual([s.service for s in specs], app.service_names)
                for s in specs:
                    self.assertIn("[Service]", s.unit)
                    self.assertIn("PartOf=homedroid.service", s.unit)
                    exec_line = next(line for line in s.unit.splitlines() if line.startswith("ExecStart="))
                    self.assertNotIn("\n", exec_line)
                    self.assertNotIn("{{secret}}", s.env_text)

    def test_alpine_process_runs_in_the_rootfs(self):
        jellyfin = next(a for a in self.apps if a.id == "jellyfin")
        (spec,) = units.specs(jellyfin, LAYOUT, None)
        self.assertIn("RootDirectory=/var/lib/homedroid/alpine", spec.unit)
        self.assertIn('ExecStart="/usr/bin/jellyfin"', spec.unit)
        self.assertIn("EnvironmentFile=/var/lib/homedroid/env/jellyfin.env", spec.unit)
        self.assertIn('PATH="/usr/local/sbin', spec.env_text)

    def test_image_process_runs_in_podman_with_resolved_binds(self):
        abs_ = next(a for a in self.apps if a.id == "audiobookshelf")
        (spec,) = units.specs(abs_, LAYOUT, None)
        self.assertEqual(spec.image, "ghcr.io/advplyr/audiobookshelf:2.38.0")
        self.assertIn('"/usr/bin/podman" "run"', spec.unit)
        self.assertIn('"--network=host"', spec.unit)
        self.assertIn('"/var/lib/homedroid/appdata/audiobookshelf/config:/config"', spec.unit)
        self.assertIn('"/var/lib/homedroid/appdata/audiobookshelf/storage:/media"', spec.unit)
        self.assertIn('"/var/lib/homedroid/helpers:/usr/local/lib/homedroid"', spec.unit)
        self.assertIn('"--entrypoint" "[\\"/bin/sh\\"]" "ghcr.io/advplyr/audiobookshelf:2.38.0" "-ec"', spec.unit)

    def test_mixed_app_has_alpine_and_image_processes(self):
        immich = next(a for a in self.apps if a.id == "immich")
        specs = {s.service: s for s in units.specs(immich, LAYOUT, "pw")}
        self.assertIsNone(specs["immich-valkey"].image)
        self.assertIn("RootDirectory=", specs["immich-valkey"].unit)
        self.assertIsNotNone(specs["immich-postgres"].image)

    def test_secret_is_required_when_used(self):
        users = [a for a in self.apps if any("{{secret}}" in v for s in a.services for v in s.env.values())]
        for app in users:
            with self.subTest(app=app.id), self.assertRaises(ValueError):
                units.specs(app, LAYOUT, None)

    def test_data_binds_cannot_escape(self):
        app = self.apps[0]
        with self.assertRaises(ValueError):
            units.resolve_binds(app, [("@data/../../etc", "/x")], LAYOUT, None)


if __name__ == "__main__":
    unittest.main()
