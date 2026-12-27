from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.error
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

with patch.object(sys, "path", [str(ROOT), *sys.path]):
    import vm_builder


class VolatileFsTests(unittest.TestCase):
    def test_script_writes_tmpfs_fstab_block(self):
        script = vm_builder.generate_volatile_fs_script()
        self.assertIn("# BEGIN yolodesk-volatile", script)
        self.assertIn("# END yolodesk-volatile", script)
        for mnt in ("/tmp", "/var/tmp", "/var/cache/apt", "/var/log"):
            self.assertRegex(script, rf"\ntmpfs {mnt} tmpfs size=\d+%,")

    def test_script_is_idempotent_by_removing_old_block_first(self):
        script = vm_builder.generate_volatile_fs_script()
        self.assertLess(script.index("sed -i '/^# BEGIN yolodesk-volatile$/"),
                        script.index("cat >> /etc/fstab"))

    def test_persistent_state_is_not_on_tmpfs(self):
        mounts = {mnt for mnt, _, _ in vm_builder.VOLATILE_TMPFS_MOUNTS}
        for path in ("/var/lib/cloud", "/var/lib/apt/lists", "/var/lib/dpkg",
                     "/var/lib/docker", "/etc", "/var/cache", "/var/lib"):
            self.assertNotIn(path, mounts)

    def test_journald_volatile_and_tmpfiles(self):
        script = vm_builder.generate_volatile_fs_script()
        self.assertIn("/etc/systemd/journald.conf.d/yolodesk-volatile.conf", script)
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


class PrebuiltBaseImageTests(unittest.TestCase):
    def test_downloads_matching_release_asset_and_updates_base_link(self):
        config = vm_builder.parse_vm_config(vm_builder.DEFAULT_CONFIG_TOML)
        cfg_hash = vm_builder.base_config_hash(config)
        with tempfile.TemporaryDirectory() as tmp:
            images_dir = Path(tmp)

            def download(url, path):
                self.assertEqual(
                    url,
                    f"{vm_builder.PREBUILT_BASE_IMAGE_RELEASE_URL}/base-{cfg_hash}.qcow2",
                )
                Path(path).write_bytes(b"qcow image")

            with (
                patch.object(vm_builder.urllib.request, "urlretrieve", side_effect=download),
                patch.object(
                    vm_builder.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(
                        [], 0, '{"format":"qcow2"}', "",
                    ),
                ),
            ):
                result = vm_builder.download_prebuilt_base_image(images_dir, config)

            self.assertEqual(result, images_dir / f"base-{cfg_hash}.qcow2")
            self.assertEqual(result.read_bytes(), b"qcow image")
            self.assertEqual(result.stat().st_mode & 0o777, 0o444)
            self.assertEqual((images_dir / "base.qcow2").resolve(), result)

    def test_missing_release_asset_falls_back_to_local_build(self):
        config = vm_builder.parse_vm_config(vm_builder.DEFAULT_CONFIG_TOML)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(
                vm_builder.urllib.request,
                "urlretrieve",
                side_effect=urllib.error.HTTPError("url", 404, "Not Found", {}, None),
            ):
                result = vm_builder.download_prebuilt_base_image(Path(tmp), config)

        self.assertIsNone(result)

    def test_rejects_non_qcow_release_asset(self):
        config = vm_builder.parse_vm_config(vm_builder.DEFAULT_CONFIG_TOML)
        with tempfile.TemporaryDirectory() as tmp:
            images_dir = Path(tmp)

            def download(_url, path):
                Path(path).write_bytes(b"not qcow")

            with (
                patch.object(vm_builder.urllib.request, "urlretrieve", side_effect=download),
                patch.object(
                    vm_builder.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(
                        [], 0, '{"format":"raw"}', "",
                    ),
                ),
            ):
                result = vm_builder.download_prebuilt_base_image(images_dir, config)

            self.assertIsNone(result)
            self.assertFalse((images_dir / "base.qcow2").exists())


if __name__ == "__main__":
    unittest.main()
