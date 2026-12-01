"""Focused V2 backup safety and portable archive tests."""

from __future__ import annotations

import shutil
import tarfile
import tempfile
import unittest
import argparse
import importlib.util
import io
import json
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
import json5

from backup import BackupManager


class PortableBackupTests(unittest.TestCase):
    """Exercise isolated full archives without production data."""

    def setUp(self) -> None:
        """Skip when the local portable reader image is unavailable."""
        if shutil.which("docker") is None:
            self.skipTest("Docker is required")
        probe = mock.Mock()
        probe.returncode = 0

    def _manager(self, root: Path) -> tuple[BackupManager, mock.Mock]:
        image = root / "images" / "demo"
        (image / "data").mkdir(parents=True)
        (image / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        (image / "data" / "active.txt").write_text("active\n", encoding="utf-8")
        external = root / "vault"
        external.mkdir()
        (external / "note.txt").write_text("external\n", encoding="utf-8")
        scripts = root / "scripts"
        scripts.mkdir()
        shutil.copy2("scripts/portable_vm_backup.sh", scripts / "portable_vm_backup.sh")
        config = {
            "root": str(root),
            "backup": {"min_free_gib": 0, "warn_vm_data_gib": 0},
            "sandboxes": {"items": {"demo": {
                "image": "demo:latest",
                "local_image_id": "demo",
                "backup": {
                    "enabled": True,
                    "interval_hours": 24,
                    "include_scripts_and_external_files": True,
                    "retention_count": 1,
                },
                "shared_directories": [{
                    "host_path": str(external),
                    "guest_path": "/workspace/vault",
                    "permission": "rw",
                    "required": True,
                }],
            }}},
        }
        sandbox = mock.Mock()
        sandbox.get_status.return_value = SimpleNamespace(running=True)
        sandbox.stop_sandbox.return_value = (True, "stopped")
        sandbox.start_sandbox.return_value = (True, "started")
        manager = BackupManager(config, str(root), sandbox, tar_binary="tar")
        manager.reconfigure()
        return manager, sandbox

    @unittest.skipUnless(Path("/var/run/docker.sock").exists(), "Docker daemon is unavailable")
    def test_portable_archive_contains_image_and_external_mount(self) -> None:
        """Publish one verified archive and restore the original running state."""
        with tempfile.TemporaryDirectory() as temporary:
            manager, sandbox = self._manager(Path(temporary))
            result = manager.run_backup("demo")
            self.assertTrue(result.success, result.message)
            sandbox.stop_sandbox.assert_called_once_with("demo")
            sandbox.start_sandbox.assert_called_once_with("demo")
            with tarfile.open(result.archive_path, "r:gz") as archive:
                names = {member.name for member in archive}
                self.assertIn("manifest.json", names)
                self.assertIn("image/data/active.txt", names)
                self.assertIn("external-1/note.txt", names)

    def test_low_space_blocks_before_vm_stop(self) -> None:
        """Refuse a run when the destination is below its reserve."""
        with tempfile.TemporaryDirectory() as temporary:
            manager, sandbox = self._manager(Path(temporary))
            with mock.patch("backup.shutil.disk_usage") as disk:
                disk.return_value = SimpleNamespace(free=49 * 1024**3)
                job = manager.list_enabled_jobs()[0]
                job.settings.min_free_gib = 50
                result = manager.run_backup("demo")
            self.assertFalse(result.success)
            self.assertIn("insufficient backup space", result.message)
            sandbox.stop_sandbox.assert_not_called()

    def test_status_reports_vm_and_space_alarms(self) -> None:
        """Expose persistent thresholds and measured sizes without mutating data."""
        with tempfile.TemporaryDirectory() as temporary:
            manager, _ = self._manager(Path(temporary))
            job = manager.list_enabled_jobs()[0]
            job.settings.warn_vm_data_gib = 0
            job.settings.min_free_gib = 50
            with mock.patch.object(manager, "_directory_bytes", return_value=1), \
                 mock.patch("backup.shutil.disk_usage") as disk:
                disk.return_value = SimpleNamespace(free=49 * 1024**3)
                row = manager.status()["sandboxes"]["demo"]
            self.assertIn("vm_too_large", row["warnings"])
            self.assertIn("backup_space_low", row["warnings"])
            self.assertEqual(row["last_archive_bytes"], 0)


class PortableRestoreTests(unittest.TestCase):
    """Restore an archive into a target that has no source VM artifacts."""

    def test_restore_creates_image_registration_and_external_tree(self) -> None:
        """Register and materialize a VM beside the two clean-distribution demos."""
        spec = importlib.util.spec_from_file_location(
            "restore_backup", Path("scripts/restore_backup.py")
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "images/default_sandbox_1").mkdir(parents=True)
            (root / "images/mcp_toolbox_1").mkdir()
            (root / "src").mkdir()
            (root / "venv/bin").mkdir(parents=True)
            (root / "config.json5").write_text(
                json5.dumps({"version": "1.0", "sandboxes": {"items": {
                    "sandbox-1": {}, "mcp-toolbox-1": {},
                }}}),
                encoding="utf-8",
            )
            manifest = {
                "format": "sndbx-portable-vm-backup",
                "version": 1,
                "sandbox_id": "portable-vm",
                "local_image_id": "portable_assistant",
                "root_registration": {
                    "run_at_startup": False,
                    "backup": {
                        "enabled": True,
                        "daily_at_utc": "03:00",
                        "include_scripts_and_external_files": True,
                    },
                },
                "sources": [
                    {"kind": "image", "name": "image", "guest_path": "/", "archive_path": "image"},
                    {"kind": "external", "name": "external-1", "guest_path": "/vault", "archive_path": "external-1"},
                ],
            }
            overlay = {
                "sandboxes": {"items": {"portable-vm": {
                    "image": "portable-assistant:latest",
                    "shared_directories": [{
                        "host_path": "/old/Vault",
                        "guest_path": "/vault",
                        "permission": "rw",
                    }],
                }}},
            }
            archive_path = root / "portable.tar.gz"
            with tarfile.open(archive_path, "w:gz") as archive:
                def add(name: str, content: bytes) -> None:
                    info = tarfile.TarInfo(name)
                    info.size = len(content)
                    info.mode = 0o600
                    archive.addfile(info, io.BytesIO(content))
                add("manifest.json", json.dumps(manifest).encode())
                add("image/sndbx.overlay.json5", json5.dumps(overlay).encode())
                add("image/.untracked-secret", b"private")
                add("image/Dockerfile", b"FROM scratch\n")
                add("image/.git/config", b"[core]\n")
                add("external-1/note.md", b"note")

            fake_config = types.ModuleType("config")
            fake_config.load_config = mock.Mock(return_value={"config": {
                "sandboxes": {"items": {"portable-vm": {}}},
            }})
            fake_sandbox = types.ModuleType("sandbox")
            fake_sandbox.DockerSandboxManager = mock.Mock()
            real_run = module.subprocess.run

            def run(command, *args, **kwargs):
                if isinstance(command, list) and command[:1] == ["tar"]:
                    command = [part for part in command if part != "--same-owner"]
                if isinstance(command, list) and command[-2:] == ["-q", str(root / "src")]:
                    return subprocess.CompletedProcess(command, 0)
                return real_run(command, *args, **kwargs)

            with mock.patch.dict(sys.modules, {"config": fake_config, "sandbox": fake_sandbox}), \
                 mock.patch.object(module.os, "geteuid", return_value=0), \
                 mock.patch.object(module.subprocess, "run", side_effect=run):
                module.restore(argparse.Namespace(
                    archive=str(archive_path),
                    root=str(root),
                    keep_registration_backup=False,
                    no_start=True,
                ))

            target = root / "images/portable_assistant"
            self.assertTrue((target / ".untracked-secret").is_file())
            self.assertTrue((target / ".git/config").is_file())
            self.assertTrue((root / "external/portable_assistant/external-1/note.md").is_file())
            restored = json5.loads((root / "config.json5").read_text(encoding="utf-8"))
            self.assertIn("portable-vm", restored["sandboxes"]["items"])
            overlay = json5.loads((target / "sndbx.overlay.json5").read_text(encoding="utf-8"))
            self.assertEqual(
                overlay["sandboxes"]["items"]["portable-vm"]["shared_directories"][0]["host_path"],
                str(root / "external/portable_assistant/external-1"),
            )
