"""Focused regressions for proposal_1 host-control and transport hardening."""

from __future__ import annotations

import asyncio
import json
import shutil
import stat
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from backup import BackupManager
from mcp_proxy import VmMcpClient
from mcp_server import MCPServer
from sandbox import DockerSandboxManager
from tools import ToolHandlers
from webui_server import SSHManager, WebUIServer


ROOT = Path(__file__).resolve().parents[1]


class AuditWorkspace:
    """Create a disposable work area below the project root."""

    def __init__(self) -> None:
        self.path = ROOT / ".test-scratch" / uuid.uuid4().hex

    def __enter__(self) -> Path:
        self.path.mkdir(parents=True)
        return self.path

    def __exit__(self, *args) -> None:
        shutil.rmtree(self.path, ignore_errors=True)
        try:
            self.path.parent.rmdir()
        except OSError:
            pass


class PrivilegedAuthorityTests(unittest.TestCase):
    """A1, A2, A3 and A5 keep mutable untrusted paths out of authority."""

    def test_backup_helper_stages_under_root_control_and_fails_on_read_error(self) -> None:
        script = (ROOT / "prepare_backup_permissions.sh").read_text(encoding="utf-8")
        self.assertIn('staging_dir="${backup_root}/.staging/${image_id}"', script)
        self.assertNotIn("--ignore-failed-read", script)
        self.assertIn('[[ ! -e "$final_archive" && ! -L "$final_archive" ]]', script)
        self.assertIn('exec 8< "$source_dir"', script)
        self.assertIn('generation.pending', script)
        self.assertIn('recover_pending_generation', script)
        archive_check = script.index('[[ -s "$final_archive" && ! -L "$final_archive" ]]')
        snapshot_move = script.index('mv -f -- "$work_snapshot" "$snapshot_path"')
        self.assertLess(archive_check, snapshot_move)

    def test_default_image_has_no_exchange_mount_key_authority(self) -> None:
        hook = (ROOT / "images/default_sandbox_1/app.py").read_text(encoding="utf-8")
        overlay = (ROOT / "images/default_sandbox_1/sndbx.overlay.json5").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("ssh-sync.json", hook)
        self.assertNotIn('"/root/.ssh"', overlay)
        self.assertIn("ssh_keys_managed", hook)

    def test_first_run_examples_are_loopback_and_do_not_ship_credentials(self) -> None:
        env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
        config = (ROOT / "config.json5.example").read_text(encoding="utf-8")
        installer = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("WEBUI_HOST=127.0.0.1", env_example)
        self.assertIn("MCP_HOST=127.0.0.1", env_example)
        self.assertNotIn("test-token-123456789", config)
        self.assertIn("secrets.token_hex", installer)
        self.assertNotIn("log_info \"ROOT_PASSWORD", installer)

    def test_image_paths_cannot_escape_images_root(self) -> None:
        with AuditWorkspace() as root:
            manager = DockerSandboxManager(
                {"root": str(root), "sandboxes": {"items": {}}}
            )
            (root / "images").mkdir()
            outside = root / "outside"
            outside.mkdir()
            (root / "images/link").symlink_to(outside, target_is_directory=True)
            self.assertIsNone(manager._resolved_image_dir("../outside"))
            self.assertIsNone(manager._resolved_image_dir("link"))

    def test_host_preparation_rejects_mutable_image_script(self) -> None:
        with AuditWorkspace() as root:
            manager = DockerSandboxManager(
                {"root": str(root), "sandboxes": {"items": {
                    "demo": {"image": "demo", "local_image_id": "demo"}
                }}}
            )
            (root / "images/demo").mkdir(parents=True)
            ok, message = manager._run_host_prepare_script(
                "demo", {"image": "demo", "host_prepare_script": "prepare.sh"}
            )
            self.assertFalse(ok)
            self.assertIn("reviewed helper", message)

    def test_host_preparation_uses_root_dispatcher_and_exact_id(self) -> None:
        manager = DockerSandboxManager(
            {"root": str(ROOT), "sandboxes": {"items": {}}}
        )
        completed = Mock(returncode=0, stdout="", stderr="")
        with patch("sandbox.subprocess.run", return_value=completed) as run:
            ok, _ = manager._run_host_prepare_script(
                "demo",
                {"host_prepare_helper_id": "prepare-permissions.sh"},
            )
        self.assertTrue(ok)
        self.assertEqual(
            run.call_args.args[0],
            [
                "sudo",
                "-n",
                "/usr/local/libexec/sndbx-host-helper",
                "prepare-permissions.sh",
            ],
        )

    def test_host_preparation_legacy_and_new_ids_cannot_disagree(self) -> None:
        manager = DockerSandboxManager(
            {"root": str(ROOT), "sandboxes": {"items": {}}}
        )
        ok, message = manager._run_host_prepare_script(
            "demo",
            {
                "host_prepare_helper_id": "new",
                "host_prepare_script": "old",
            },
        )
        self.assertFalse(ok)
        self.assertIn("disagree", message)


class SshStateAndBackupTests(unittest.TestCase):
    """A4 and A6 protect process identity, state and backup chains."""

    def test_reused_pid_is_not_signalled(self) -> None:
        with AuditWorkspace() as root:
            manager = SSHManager(root, [30200, 30201])
            row = {
                "socat_pid": 123,
                "port": 30200,
                "container_ip": "10.0.0.2",
                "start_ticks": 10,
            }
            with patch.object(manager, "_process_start_ticks", return_value=11), patch(
                "webui_server.os.kill"
            ) as kill:
                self.assertFalse(manager._terminate_owned(row))
            kill.assert_not_called()

    def test_atomic_ssh_state_is_private(self) -> None:
        with AuditWorkspace() as root:
            manager = SSHManager(root, [30200, 30201])
            manager._save({"demo": {"port": 30200}})
            self.assertEqual(stat.S_IMODE(manager.path.stat().st_mode), 0o600)
            self.assertFalse(list(manager.data_dir.glob("*.tmp")))

    def test_missing_archive_forces_a_new_full_chain(self) -> None:
        with AuditWorkspace() as root:
            (root / "images/demo").mkdir(parents=True)
            (root / "backup/demo").mkdir(parents=True)
            manager = BackupManager(
                {"root": str(root), "sandboxes": {"items": {}}}, str(root), Mock()
            )
            job = Mock()
            job.local_image_id = "demo"
            job.backup_dir = root / "backup/demo"
            job.settings.interval_hours = 24
            job.settings.full_every = 7
            (job.backup_dir / "demo.chain.json").write_text(json.dumps({
                "last_full": {"archive": "demo-deleted-full.tar.gz"},
                "archives": ["demo-deleted-full.tar.gz"],
            }))
            self.assertEqual(manager._decide_archive_type(job), "full")

    def test_backup_thread_cancellation_is_explicit(self) -> None:
        with AuditWorkspace() as root:
            (root / "images/demo").mkdir(parents=True)
            (root / "images/demo/file").write_text("data")
            manager = BackupManager(
                {"root": str(root), "sandboxes": {"items": {}}}, str(root), Mock()
            )
            manager.config = {"sandboxes": {"items": {
                "demo": {
                    "image": "demo",
                    "local_image_id": "demo",
                    "backup": {"enabled": True, "interval_hours": 1, "full_every": 7},
                }
            }}}
            manager.reconfigure()
            cancel = threading.Event()
            cancel.set()
            result = manager.run_backup("demo", cancel_event=cancel)
            self.assertFalse(result.success)
            self.assertIn("cancelled", result.message)
            self.assertFalse(list((root / "backup/demo").glob("*.tar.gz")))

    def test_root_helper_incremental_requires_matching_generation_marker(self) -> None:
        with AuditWorkspace() as root:
            backup_dir = root / "backup/demo"
            backup_dir.mkdir(parents=True)
            recent = datetime.now(timezone.utc) - timedelta(hours=1)
            archive = backup_dir / (
                f"demo-{recent.strftime('%Y-%m-%dT%H%M%S.000Z')}-full.tar.gz"
            )
            archive.write_bytes(b"archive")
            job = Mock(
                local_image_id="demo",
                backup_dir=backup_dir,
            )
            job.settings.interval_hours = 24
            job.settings.full_every = 7
            manager = BackupManager(
                {"root": str(root), "sandboxes": {"items": {}}},
                str(root),
                Mock(),
                backup_helper_path="/usr/local/libexec/sndbx-backup-helper",
            )
            self.assertEqual(manager._decide_archive_type(job), "full")
            (backup_dir / ".demo.generation.json").write_text(json.dumps({
                "archive": archive.name,
                "archive_type": "full",
                "snapshot_sha256": "abc",
            }))
            self.assertEqual(manager._decide_archive_type(job), "incremental")


class ListenerAndRetentionTests(unittest.TestCase):
    """A7 and A8 preserve responsiveness and avoid payload-by-default logs."""

    def test_default_rpc_log_contains_metadata_not_payload(self) -> None:
        with AuditWorkspace() as root:
            (root / "logs").mkdir()
            server = MCPServer("127.0.0.1", 0, {
                "root": str(root),
                "logging": {"log_mcp_requests": True},
            })
            server._log_rpc("request", {
                "id": 1,
                "method": "execute_command",
                "params": {"command": "secret command"},
            })
            raw = (root / "logs/mcp_requests.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("secret command", raw)
            self.assertIn("command", raw)
            if server._request_log_file is not None:
                server._request_log_file.close()
                server._request_log_file = None

    def test_listener_supervision_rejects_early_exit(self) -> None:
        from app import SNDBXApp

        async def scenario():
            app = SNDBXApp()
            app.mcp_server = Mock()
            app.webui_server = Mock()
            app.mcp_server.stop = Mock(return_value=asyncio.sleep(0))
            app.webui_server.stop = Mock(return_value=asyncio.sleep(0))
            mcp = asyncio.create_task(asyncio.sleep(0))
            web = asyncio.create_task(asyncio.sleep(10))
            ready = {asyncio.create_task(asyncio.sleep(10)), asyncio.create_task(asyncio.sleep(10))}
            await app._wait_for_listeners(mcp, web, ready)

        with self.assertRaises(RuntimeError):
            asyncio.run(scenario())

    def test_mcp_and_webui_share_manager_operation_lock(self) -> None:
        async def scenario():
            manager = DockerSandboxManager(
                {"root": str(ROOT), "sandboxes": {"items": {}}}
            )
            tools = ToolHandlers(manager, {"envids": {}})
            webui = object.__new__(WebUIServer)
            webui.sandbox_manager = manager
            webui._sandbox_locks = {}
            entered = threading.Event()
            release = threading.Event()
            second_entered = threading.Event()

            def first():
                entered.set()
                release.wait(2)

            def second():
                second_entered.set()

            first_task = asyncio.create_task(
                tools._run_blocking("demo", first)
            )
            await asyncio.to_thread(entered.wait, 1)
            second_task = asyncio.create_task(
                webui._run_blocking("demo", second)
            )
            await asyncio.sleep(0.05)
            self.assertFalse(second_entered.is_set())
            release.set()
            await asyncio.gather(first_task, second_task)
            self.assertTrue(second_entered.is_set())

        asyncio.run(scenario())

    def test_sse_queue_is_removed_when_prepare_fails(self) -> None:
        async def scenario():
            server = MCPServer("127.0.0.1", 0, {})
            request = Mock()
            request.query = {}
            request.headers = {}
            request.remote = "127.0.0.1"
            stream = Mock()

            async def fail_prepare(_request):
                raise ConnectionResetError("closed")

            stream.prepare = fail_prepare
            with patch("mcp_server.web.StreamResponse", return_value=stream):
                await server.handle_legacy_sse(request)
            self.assertEqual(server._sse_queues, {})

        asyncio.run(scenario())


class TransportAndFrontendTests(unittest.TestCase):
    """A9 and A10 enforce correlation, limits and data-only rendering."""

    def test_proxy_ignores_notifications_until_matching_id(self) -> None:
        async def scenario():
            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            async with server:
                client = VmMcpClient("127.0.0.1", port)
                return await client.call({
                    "jsonrpc": "2.0", "id": 9, "method": "tools/list"
                })

        async def handle(reader, writer):
            request = json.loads((await reader.readline()).decode())
            writer.write(json.dumps({
                "jsonrpc": "2.0", "id": request["id"], "result": {}
            }).encode() + b"\n")
            await writer.drain()
            await reader.readline()
            writer.write(b'{"jsonrpc":"2.0","method":"notify","params":{}}\n')
            writer.write(b'{"jsonrpc":"2.0","id":8,"result":{}}\n')
            request = json.loads((await reader.readline()).decode())
            writer.write(json.dumps({
                "jsonrpc": "2.0", "id": request["id"], "result": {"matched": True}
            }).encode() + b"\n")
            await writer.drain()
            writer.close()

        self.assertTrue(asyncio.run(scenario())["result"]["matched"])

    def test_frontend_has_no_inline_executable_handlers(self) -> None:
        js = (ROOT / "src/webui/frontend/app.js").read_text(encoding="utf-8")
        html = (ROOT / "src/webui/frontend/index.html").read_text(encoding="utf-8")
        self.assertNotIn("onclick=", js + html)
        self.assertNotIn("onchange=", js + html)
        self.assertIn("data-sandbox-action", js)
        self.assertIn("data-image-action", js)


if __name__ == "__main__":
    unittest.main()
