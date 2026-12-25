from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

with patch.object(sys, "path", [str(ROOT), *sys.path]):
    import vm_builder


class VolatileFsTests(unittest.TestCase):
    def test_script_writes_tmpfs_fstab_block(self):
        script = vm_builder.generate_volatile_fs_script()
        self.assertIn("# BEGIN holodeck-volatile", script)
        self.assertIn("# END holodeck-volatile", script)
        for mnt in ("/tmp", "/var/tmp", "/var/cache/apt", "/var/log"):
            self.assertRegex(script, rf"\ntmpfs {mnt} tmpfs size=\d+%,")

    def test_script_is_idempotent_by_removing_old_block_first(self):
        script = vm_builder.generate_volatile_fs_script()
        self.assertLess(script.index("sed -i '/^# BEGIN holodeck-volatile$/"),
                        script.index("cat >> /etc/fstab"))

    def test_persistent_state_is_not_on_tmpfs(self):
        mounts = {mnt for mnt, _, _ in vm_builder.VOLATILE_TMPFS_MOUNTS}
        for path in ("/var/lib/cloud", "/var/lib/apt/lists", "/var/lib/dpkg",
                     "/var/lib/docker", "/etc", "/var/cache", "/var/lib"):
            self.assertNotIn(path, mounts)

    def test_journald_volatile_and_tmpfiles(self):
        script = vm_builder.generate_volatile_fs_script()
        self.assertIn("/etc/systemd/journald.conf.d/holodeck-volatile.conf", script)
        self.assertIn("Storage=volatile", script)
        self.assertIn("d /var/log/apt ", script)
        self.assertIn("d /var/cache/apt/archives/partial ", script)

    def test_var_log_mounted_before_cloud_init(self):
        opts = dict((m, o) for m, _, o in vm_builder.VOLATILE_TMPFS_MOUNTS)["/var/log"]
        self.assertIn("x-systemd.before=cloud-init-local.service", opts)

    def test_layout_version_changes_base_hash(self):
        config = vm_builder.parse_vm_config(vm_builder.DEFAULT_CONFIG_TOML)
        h1 = vm_builder.base_config_hash(config)
        with patch.object(vm_builder, "BASE_LAYOUT_VERSION", vm_builder.BASE_LAYOUT_VERSION + 1):
            h2 = vm_builder.base_config_hash(config)
        self.assertNotEqual(h1, h2)


if __name__ == "__main__":
    unittest.main()
