import json
import os
import unittest

from hdlinux import updates as u

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


class UpdatesTest(unittest.TestCase):
    def test_apk(self):
        db = "P:jellyfin\nV:10.10.6-r0\n\nP:jellyfin-web\nV:10.10.6-r0\n"
        installed = u.parse_apk_installed(db)
        self.assertEqual(installed, {"jellyfin": "10.10.6-r0", "jellyfin-web": "10.10.6-r0"})
        up = u.parse_apk_upgradable("jellyfin-10.10.6-r0 < 10.10.7-r0\nnoise\n", installed)
        self.assertEqual(up, {"jellyfin": "10.10.7-r0"})
        self.assertEqual(u.check_apk(["jellyfin", "jellyfin-web"], installed, up)["status"], u.OUTDATED)
        self.assertEqual(u.check_apk(["jellyfin", "jellyfin-web"], installed, {})["status"], u.CURRENT)
        self.assertEqual(u.check_apk(["jellyfin", "new-dep"], installed, {})["status"], u.UNKNOWN)

    def test_oci(self):
        exp = {"server": "ghcr.io/x/app:2.0"}
        self.assertEqual(u.check_oci(exp, {"server": "ghcr.io/x/app:2.0"})["status"], u.CURRENT)
        r = u.check_oci(exp, {"server": "ghcr.io/x/app:1.9"})
        self.assertEqual((r["status"], r["installedVersion"], r["availableVersion"]), (u.OUTDATED, "1.9", "2.0"))
        self.assertEqual(u.check_oci(exp, {})["status"], u.UNKNOWN)

    def test_stamp_and_media_stack(self):
        script = open(os.path.join(REPO, "app/src/main/assets/media-stack.sh")).read()
        targets = u.media_stack_targets(script)
        ver, sha = targets[("prowlarr", "aarch64")]
        self.assertRegex(sha, "^[0-9a-f]{64}$")
        self.assertEqual(u.check_stamp(sha, sha, ver)["status"], u.CURRENT)
        self.assertEqual(u.check_stamp(None, sha, ver)["status"], u.OUTDATED)
        self.assertEqual(u.check_stamp("1.2.0/1.9", "1.2.0/2.0.0")["installedVersion"], "1.2.0")

    def test_pypi(self):
        doc = json.dumps({"info": {"version": "2026.12.1", "requires_python": ">=3.13"},
                          "releases": {"2026.11.0": [{"requires_python": ">=3.12"}], "2026.12.1": [{"requires_python": ">=3.13"}]}})
        self.assertEqual(u.latest_pypi(doc, "3.12.4"), "2026.11.0")
        self.assertEqual(u.check_pypi("2026.11.0", doc, "3.13.1")["status"], u.OUTDATED)
        self.assertEqual(u.check_pypi("2026.12.1", doc, "3.13.1")["status"], u.CURRENT)
        self.assertTrue(u.python_satisfies("3.13.2", ">=3.12,<3.14"))
        self.assertFalse(u.python_satisfies("3.11", "~=3.12"))
        self.assertGreater(u.compare("1.0.post1", "1.0"), 0)
        self.assertLess(u.compare("1.0rc1", "1.0"), 0)


if __name__ == "__main__":
    unittest.main()
