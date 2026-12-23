"""USB disks: only USB partitions are listed, only Homedroid's own mount points are ever unmounted."""
import os
import shutil
import tempfile
import unittest

from hdlinux import disks as d
from hdlinux.features import Invalid, Store

BLKID = '''/dev/sdb1: LABEL="My "Disk"" UUID="1A2B-3C4D" BLOCK_SIZE="512" TYPE="vfat" PARTUUID="x"
/dev/sdb2: UUID="0f2e6c1a-8d3b-4c55-9a7e-111122223333" TYPE="ext4"
/dev/sda1: UUID="dead-beef" TYPE="ext4"
'''


class DisksTest(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        sysb = os.path.join(self.t, "sys", "block")
        dev = os.path.join(self.t, "sys", "devices")
        # sda is the phone's own storage (no /usb in its path), sdb a USB stick with two partitions
        for name, path in (("sda", "platform/ufs/host0/sda"), ("sdb", "platform/xhci/usb1/1-1/host1/sdb")):
            real = os.path.join(dev, path)
            os.makedirs(real)
            with open(os.path.join(real, "size"), "w") as f:
                f.write("1000000")
            with open(os.path.join(real, "dev"), "w") as f:
                f.write("8:0")
            for i in (1, 2):
                p = os.path.join(real, f"{name}{i}")
                os.makedirs(p)
                for k, v in (("partition", str(i)), ("size", "400000"), ("dev", f"8:{i}")):
                    with open(os.path.join(p, k), "w") as f:
                        f.write(v)
            os.makedirs(sysb, exist_ok=True)
            os.symlink(real, os.path.join(sysb, name))
        self.root = os.path.join(self.t, "media")

    def tearDown(self):
        shutil.rmtree(self.t)

    def scan(self, mounts=""):
        return d.scan(os.path.join(self.t, "sys"), BLKID, mounts, self.root)

    def test_scan(self):
        parts = self.scan(f"/dev/sdb2 {self.root}/0f2e6c1a-8d3b-4c55-9a7e-111122223333 ext4 rw,nosuid 0 0\n")
        self.assertEqual([p["name"] for p in parts], ["sdb1", "sdb2"])  # never sda
        self.assertEqual(parts[0]["label"], 'My "Disk"')
        self.assertEqual((parts[0]["state"], parts[0]["type"], parts[0]["mountable"]), ("free", "vfat", True))
        self.assertEqual(parts[1]["state"], "ours")
        other = self.scan("/dev/sdb1 /mnt/x vfat ro 0 0\n")
        self.assertEqual((other[0]["state"], other[0]["readOnly"]), ("other", True))

    def test_settings_and_options(self):
        self.assertEqual(d.settings({"disks": [{"uuid": "1A2B-3C4D", "mount": 1}]}, {}),
                         {"disks": [{"uuid": "1A2B-3C4D", "mount": True, "writable": False}]})
        for bad in ({"disks": [{"uuid": "../x"}]}, {"disks": [{"uuid": "abc"}, {"uuid": "ABC"}]}, {"disks": "x"}):
            with self.assertRaises(Invalid):
                d.settings(bad, {})
        self.assertEqual(d.mount_options("ext4", True, 1000, 1000), [("ext4", "rw,nosuid,nodev,noexec,noatime")])
        self.assertIn("uid=1000", d.mount_options("vfat", False, 1000, 1000)[0][1])
        self.assertEqual([x[0] for x in d.mount_options("ntfs", True, 0, 0)], ["ntfs3", "ntfs", "ntfs"])
        self.assertTrue(d.mount_options("ntfs", True, 0, 0)[-1][1].startswith("ro,"))
        self.assertTrue(d.is_ours("/media/homedroid/1A2B-3C4D"))
        self.assertFalse(d.is_ours("/media/homedroid/a/b"))
        self.assertFalse(d.is_ours("/media/homedroid"))

    def test_apply_mounts_and_never_touches_others(self):
        calls, mounts = [], {"text": "/dev/sdb1 /mnt/x vfat rw 0 0\n"}

        def run(argv):
            calls.append(argv)
            if argv[0] == "mount" and "-t" in argv:
                mounts["text"] += f"{argv[-2]} {argv[-1]} {argv[2]} rw 0 0\n"
            if argv[0] == "umount":
                mounts["text"] = "".join(l for l in mounts["text"].splitlines(True) if argv[-1] not in l)
            return 0, ""
        f = d.Disks(Store(os.path.join(self.t, "s.json")), root=self.root, run=run,
                    scanner=lambda root: d.scan(os.path.join(self.t, "sys"), BLKID, mounts["text"], root))
        u2 = "0f2e6c1a-8d3b-4c55-9a7e-111122223333"
        s = d.settings({"disks": [{"uuid": "1A2B-3C4D", "mount": True}, {"uuid": u2, "mount": True, "writable": True}]}, {})
        self.assertTrue(f.apply(s).ok)
        self.assertEqual([c for c in calls if c[0] == "mount"], [["mount", "-t", "ext4", "-o", "rw,nosuid,nodev,noexec,noatime", "/dev/sdb2", f"{self.root}/{u2}"]])
        st = f.status(s)
        self.assertEqual({x["uuid"]: x["note"] for x in st["disks"]}, {"1A2B-3C4D": "other", u2: ""})
        self.assertEqual(st["disks"][1]["state"], "ours")
        # eject, then turning the feature off unmounts only what is ours
        self.assertTrue(f.action("eject", {"uuid": u2}, s).ok)
        self.assertIn(["umount", f"{self.root}/{u2}"], calls)
        self.assertFalse(f.action("eject", {"uuid": "1A2B-3C4D"}, s).ok)
        self.assertEqual(f.action("own", {"uuid": "../../etc"}, s).code, "invalid_uuid")
        self.assertIn("/mnt/x", mounts["text"])

    def test_mounted_volumes(self):
        v = d.mounted_volumes("/dev/sdb1 /media/homedroid/1A2B-3C4D vfat ro 0 0\n/dev/sdc1 /media/homedroid/x/y ext4 rw 0 0\n")
        self.assertEqual([(x["uuid"], x["readOnly"]) for x in v], [("1A2B-3C4D", True)])


if __name__ == "__main__":
    unittest.main()
