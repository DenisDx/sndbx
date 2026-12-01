"""sndbx Web UI backend (FastAPI).

Provides:
- Login/logout with file-based sessions
- Dashboard status and sandbox actions
- Placeholder pages for settings/console in frontend
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import pty
import re
import shlex
import signal
import secrets
import struct
import subprocess
import termios
import threading
import time
import tty
import asyncio
from contextlib import contextmanager
from urllib.parse import urlparse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp
import uvicorn
from fastapi import Cookie, Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect, status
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from logging_utils import get_logger
from monitoring import SandboxMonitor
from kata import kata_runtime_paths

logger = get_logger("webui")
ssh_logger = get_logger("ssh")


def _utc_now() -> datetime:
    """Return current UTC time."""
    return datetime.now(timezone.utc)


def _constant_eq(a: str, b: str) -> bool:
    """Constant-time comparison for credentials/token checks."""
    return hmac.compare_digest((a or "").encode(), (b or "").encode())


class SessionStore:
    """File-based session storage in sessions/<sha256(token)>.json."""

    def __init__(self, root_dir: Path, ttl_seconds: int):
        self.root_dir = root_dir
        self.ttl_seconds = max(60, int(ttl_seconds or 86400))
        self.sessions_dir = self.root_dir / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.sessions_dir, 0o700)

    def _session_path(self, token: str) -> Path:
        """Map token to session file path."""
        digest = hashlib.sha256(token.encode()).hexdigest()
        return self.sessions_dir / f"{digest}.json"

    def cleanup_expired(self) -> None:
        """Delete expired sessions from storage."""
        now = _utc_now()
        for path in self.sessions_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                exp = datetime.fromisoformat(data.get("expires_at", ""))
                if exp <= now:
                    path.unlink(missing_ok=True)
            except Exception:
                path.unlink(missing_ok=True)

    def create(self, login: str, permissions: List[str]) -> str:
        """Create new session and return token."""
        self.cleanup_expired()
        token = secrets.token_hex(32)
        now = _utc_now()
        payload = {
            "login": login,
            "permissions": permissions,
            "created_at": now.isoformat(),
            "expires_at": (now.timestamp() + self.ttl_seconds),
        }
        payload["expires_at"] = datetime.fromtimestamp(payload["expires_at"], tz=timezone.utc).isoformat()
        path = self._session_path(token)
        path.write_text(json.dumps(payload, ensure_ascii=True, indent=2), encoding="utf-8")
        path.chmod(0o600)
        return token

    def get(self, token: str) -> Optional[Dict[str, Any]]:
        """Return session payload for valid token, otherwise None."""
        if not token:
            return None

        path = self._session_path(token)
        if not path.exists():
            return None

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            exp = datetime.fromisoformat(data.get("expires_at", ""))
            if exp <= _utc_now():
                path.unlink(missing_ok=True)
                return None
            return data
        except Exception:
            path.unlink(missing_ok=True)
            return None

    def delete(self, token: str) -> None:
        """Delete session by token if exists."""
        if token:
            self._session_path(token).unlink(missing_ok=True)


class SSHManager:
    """SSH port reservation and socat forwarder management for sandbox SSH access.

    Reserves host ports from a configured pool and maintains socat processes that
    forward <host_port> -> <container_ip>:22 so clients can SSH into sandboxes.
    State is persisted in data/ssh_allocations.json to survive Web UI restarts.
    """

    def __init__(self, root_dir: Path, port_range: List[int], session_ttl_seconds: int = 3600):
        self.root_dir = root_dir
        self.data_dir = root_dir / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "ssh_allocations.json"
        self._lock = threading.Lock()
        self.session_ttl_seconds = max(0, int(session_ttl_seconds or 0))

        start = int(port_range[0]) if len(port_range) > 0 else 30200
        end = int(port_range[1]) if len(port_range) > 1 else 30210
        if end < start:
            start, end = end, start
        self.start = start
        self.end = end

    def _load(self) -> Dict[str, Dict[str, Any]]:
        """Load allocations map from disk."""
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self, data: Dict[str, Dict[str, Any]]) -> None:
        """Atomically persist allocations with private file permissions."""
        temp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        with temp.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=True, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        temp.replace(self.path)

    @contextmanager
    def _exclusive_state(self):
        """Serialize allocation transactions across manager processes."""
        lock_path = self.path.with_name(f".{self.path.name}.lock")
        with lock_path.open("a+", encoding="utf-8") as handle:
            os.chmod(lock_path, 0o600)
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def get(self, sandbox_id: str) -> Optional[int]:
        """Return reserved host port for sandbox if present."""
        data = self._load()
        row = data.get(sandbox_id)
        if not row:
            return None
        try:
            return int(row["port"])
        except Exception:
            return None

    def _is_alive(self, pid: int) -> bool:
        """Check whether the socat process with given PID is still running."""
        try:
            os.kill(pid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    @staticmethod
    def _process_start_ticks(pid: int) -> Optional[int]:
        """Return the Linux process start time for PID reuse detection."""
        try:
            text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            close = text.rfind(")")
            fields = text[close + 2:].split()
            return int(fields[19])
        except (OSError, ValueError, IndexError):
            return None

    @staticmethod
    def _process_cmdline(pid: int) -> List[str]:
        """Return argv for a live process from procfs."""
        try:
            return [
                part.decode("utf-8", errors="replace")
                for part in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
                if part
            ]
        except OSError:
            return []

    def _owns_forwarder(self, row: Dict[str, Any]) -> bool:
        """Return whether the recorded PID still identifies the original socat."""
        try:
            pid = int(row["socat_pid"])
            port = int(row["port"])
        except (KeyError, TypeError, ValueError):
            return False
        start_ticks = self._process_start_ticks(pid)
        argv = self._process_cmdline(pid)
        expected_start = row.get("start_ticks")
        if start_ticks is None or expected_start != start_ticks:
            return False
        return (
            bool(argv)
            and Path(argv[0]).name == "socat"
            and f"TCP-LISTEN:{port},fork,reuseaddr" in argv
            and f"TCP:{row.get('container_ip')}:22" in argv
        )

    def _terminate_owned(self, row: Dict[str, Any]) -> bool:
        """Terminate an owned forwarder with TERM/KILL deadlines."""
        if not self._owns_forwarder(row):
            return False
        pid = int(row["socat_pid"])
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return False
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and self._owns_forwarder(row):
            time.sleep(0.05)
        if self._owns_forwarder(row):
            try:
                os.kill(pid, signal.SIGKILL)
                return True
            except (ProcessLookupError, PermissionError):
                return False
        return True

    def open(self, sandbox_id: str, container_ip: str) -> tuple[bool, Optional[int], Optional[str]]:
        """Reserve and persist one forwarder under the allocation lock."""
        with self._exclusive_state():
            return self._open_unlocked(sandbox_id, container_ip)

    def _open_unlocked(
        self, sandbox_id: str, container_ip: str
    ) -> tuple[bool, Optional[int], Optional[str]]:
        """Reserve a host port and start a socat forwarder to container_ip:22.

        Returns (ok, host_port, error_message).
        """
        with self._lock:
            data = self._load()

            row = data.get(sandbox_id, {})
            existing_port = row.get("port")
            existing_pid = row.get("socat_pid")

            if existing_port and existing_pid and self._owns_forwarder(row):
                return True, int(existing_port), None

            if existing_pid:
                self._terminate_owned(row)

        # Pick a free port.
        used = {int(v.get("port")) for v in data.values() if isinstance(v, dict) and "port" in v}
        chosen: Optional[int] = None
        if existing_port and int(existing_port) not in used - {int(existing_port)}:
            chosen = int(existing_port)
        else:
            for p in range(self.start, self.end + 1):
                if p not in used:
                    chosen = p
                    break
        if chosen is None:
            return False, None, "no_ports_available"

        # Start socat forwarder on the host.
        try:
            proc = subprocess.Popen(
                [
                    "socat",
                    f"TCP-LISTEN:{chosen},fork,reuseaddr",
                    f"TCP:{container_ip}:22",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except FileNotFoundError:
            return False, None, "socat_not_installed"
        except Exception as exc:
            return False, None, str(exc)

        # Brief settle time then confirm it is still alive.
        import time as _time
        _time.sleep(0.3)
        if not self._is_alive(proc.pid):
            return False, None, f"socat exited immediately (port {chosen} busy or container unreachable)"

        with self._lock:
            data[sandbox_id] = {
            "port": chosen,
            "socat_pid": proc.pid,
            "container_ip": container_ip,
            "allocated_at": _utc_now().isoformat(),
            "start_ticks": self._process_start_ticks(proc.pid),
            }
            self._save(data)
        ssh_logger.info("socat forwarder started: host:%d -> %s:22 (pid %d)", chosen, container_ip, proc.pid)
        return True, chosen, None

    def close(self, sandbox_id: str) -> bool:
        """Kill socat forwarder and release port for sandbox."""
        with self._exclusive_state(), self._lock:
            data = self._load()
            row = data.pop(sandbox_id, None)
            if row is None:
                return False
            self._terminate_owned(row)
            self._save(data)
        ssh_logger.info("SSH forwarder closed for sandbox '%s'", sandbox_id)
        return True

    def cleanup_dead_forwarders(self) -> None:
        """Remove stale entries whose socat processes have already died."""
        with self._exclusive_state(), self._lock:
            data = self._load()
            changed = False
            for sid, row in list(data.items()):
                pid = row.get("socat_pid")
                if pid and not self._owns_forwarder(row):
                    ssh_logger.info("Removing stale SSH forwarder record for sandbox '%s' (pid %d dead)", sid, pid)
                    del data[sid]
                    changed = True
            if changed:
                self._save(data)

    def expire_stale(self, now: Optional[datetime] = None) -> List[str]:
        """Release forwarders whose reservation is older than the session TTL.

        input: optional reference time (defaults to now)
        output: sandbox ids whose forwarder was released
        """
        if self.session_ttl_seconds <= 0:
            return []
        reference = now or _utc_now()
        cutoff = reference.timestamp() - self.session_ttl_seconds
        with self._exclusive_state(), self._lock:
            data = self._load()
            expired: List[str] = []
            for sandbox_id, row in list(data.items()):
                if not isinstance(row, dict):
                    continue
                allocated = row.get("allocated_at")
                try:
                    stamp = datetime.fromisoformat(str(allocated))
                except (TypeError, ValueError):
                    continue
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                if stamp.timestamp() > cutoff:
                    continue
                self._terminate_owned(row)
                del data[sandbox_id]
                expired.append(sandbox_id)
                ssh_logger.info(
                    "Released SSH forwarder for sandbox '%s' after the %d s session TTL",
                    sandbox_id,
                    self.session_ttl_seconds,
                )
            if expired:
                self._save(data)
        return expired


class MCPClient:
    """Client for connecting to MCP server."""

    def __init__(self, host: str, port: int, token: str = "", timeout: float = 10.0):
        self.host = host
        self.port = port
        self.token = token
        self.timeout = timeout

    def _url(self) -> str:
        """Build MCP HTTP endpoint URL."""
        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        return f"http://{host}:{self.port}/mcp"

    async def _post(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Send one MCP JSON-RPC request via HTTP POST."""
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        timeout = aiohttp.ClientTimeout(total=self.timeout)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(self._url(), json=payload, headers=headers, allow_redirects=False) as response:
                    if 300 <= response.status < 400:
                        return {"error": f"MCP endpoint returned redirect (HTTP {response.status})"}
                    data = await response.json(content_type=None)
                    if response.status >= 400 and not isinstance(data, dict):
                        return {"error": f"HTTP {response.status}", "response": data}
                    if isinstance(data, dict):
                        return data
                    return {"error": "Invalid response format", "response": data}
        except asyncio.TimeoutError:
            return {"error": f"Connection timeout after {self.timeout}s"}
        except Exception as exc:
            return {"error": str(exc)}

    async def get_tools(self) -> Dict[str, Any]:
        """Get list of tools from MCP server."""
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
        }
        if self.token:
            request["token"] = self.token
        return await self._post(request)

    async def call_tool(self, request_obj: Dict[str, Any]) -> Dict[str, Any]:
        """Send a prepared JSON-RPC object to MCP server.

        Input: request object from UI.
        Output: parsed JSON response map.
        """
        request = dict(request_obj or {})
        if self.token:
            request["token"] = self.token
        return await self._post(request)


class ActionRequest(BaseModel):
    """Dashboard action payload."""

    action: str


class MCPCallRequest(BaseModel):
    """MCP tool call request."""
    request: Dict[str, Any] = {}
    method: str
    params: Dict[str, Any] = {}
    server_url: str = ""
    token: str = ""


class MCPToolsRequest(BaseModel):
    """MCP tools list request."""
    server_url: str = ""
    token: str = ""


class WebUIServer:
    """Web UI server wrapper around FastAPI/uvicorn."""

    def __init__(
        self,
        root_dir: Path,
        config: Dict[str, Any],
        sandbox_manager: Any,
        settings: Any = None,
        backup_manager: Any = None,
    ):
        self.root_dir = Path(root_dir)
        self.config = config
        self.sandbox_manager = sandbox_manager
        self.settings = settings
        self.backup_manager = backup_manager

        webui_cfg = config.get("webui", {})
        self.host = str(webui_cfg.get("bind", "127.0.0.1"))
        self.port = int(webui_cfg.get("port", 30080))

        auth_cfg = webui_cfg.get("auth", {})
        self.users = list(auth_cfg.get("users", []))
        self.session_ttl = int(auth_cfg.get("session_ttl", 86400))

        ssh_cfg = config.get("ssh", {})
        self.ssh_pool = SSHManager(
            self.root_dir,
            ssh_cfg.get("port_range", [30200, 30210]),
            session_ttl_seconds=int(ssh_cfg.get("session_ttl", 3600) or 0),
        )
        self.ssh_pool.cleanup_dead_forwarders()
        self.ssh_pool.expire_stale()
        self.sessions = SessionStore(self.root_dir, self.session_ttl)
        self.monitor = SandboxMonitor(self.sandbox_manager, self.config)

        self.app = self._create_app()
        self._server: Optional[uvicorn.Server] = None
        self.started_event = asyncio.Event()
        self._ssh_expiry_task: Optional[asyncio.Task] = None
        self._restart_requested_at_monotonic: float = 0.0
        self._restart_state_ttl_sec: float = 120.0
        self._image_builds: Dict[str, Dict[str, Any]] = {}
        self._image_builds_lock = threading.Lock()
        self._sandbox_locks: Dict[str, asyncio.Lock] = {}

    async def _run_blocking(self, sandbox_id: str, function, *args):
        """Run one blocking operation through the shared manager boundary lock."""
        if sandbox_id:
            lock = self._sandbox_locks.setdefault(sandbox_id, asyncio.Lock())
            async with lock:
                operation_lock = getattr(type(self.sandbox_manager), "operation_lock", None)

                def invoke():
                    if operation_lock is None:
                        return function(*args)
                    with operation_lock(self.sandbox_manager, sandbox_id):
                        return function(*args)

                return await asyncio.to_thread(invoke)
        return await asyncio.to_thread(function, *args)

    def _startup_overrides_path(self) -> Path:
        """Return the persistent Auto-start override state-file path."""
        return self.root_dir / "data" / "sandbox_startup_overrides.json"

    def _set_sandbox_auto_start(
        self, sandbox_id: str, enabled: bool, session: Optional[Dict[str, Any]] = None
    ) -> tuple[bool, str]:
        """Persist and apply a sandbox Auto-start setting.

        With the aiset backend the value is written to the root config.json5.
        The legacy file-based path remains for the transitional backend only.
        """
        sandboxes = self.config.get("sandboxes", {}).get("items", {})
        sandbox_cfg = sandboxes.get(sandbox_id)
        if not isinstance(sandbox_cfg, dict):
            return False, f"Sandbox '{sandbox_id}' not found"

        if self.settings is not None:
            from settings.principals import principal_from_session

            try:
                self.settings.apply_auto_start(
                    sandbox_id, enabled, principal_from_session(session)
                )
            except Exception as error:
                return False, f"Could not save Auto-start setting: {error}"
            sandbox_cfg["run_at_startup"] = enabled
            self.sandbox_manager.sandbox_configs[sandbox_id]["run_at_startup"] = enabled
            state = "enabled" if enabled else "disabled"
            return True, f"Auto-start {state} for '{sandbox_id}'"

        path = self._startup_overrides_path()
        try:
            overrides = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            if not isinstance(overrides, dict):
                return False, "Sandbox startup overrides are invalid"
            overrides[sandbox_id] = enabled
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary_path = path.with_suffix(".tmp")
            temporary_path.write_text(json.dumps(overrides, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
            temporary_path.replace(path)
        except (OSError, json.JSONDecodeError) as error:
            return False, f"Could not save Auto-start setting: {error}"

        sandbox_cfg["run_at_startup"] = enabled
        self.sandbox_manager.sandbox_configs[sandbox_id]["run_at_startup"] = enabled
        state = "enabled" if enabled else "disabled"
        return True, f"Auto-start {state} for '{sandbox_id}'"

    def _mark_restarting(self) -> None:
        """Mark service state as restarting for status API consumers."""
        self._restart_requested_at_monotonic = asyncio.get_running_loop().time()

    async def _restart_service_soon(self, delay_seconds: float = 0.4) -> None:
        """Restart the manager without running its sandbox-stopping shutdown path."""
        await asyncio.sleep(max(0.05, float(delay_seconds or 0.0)))

        unit_name = os.environ.get("SNDBX_SYSTEMD_UNIT", "sndbx")
        restart_cmd = ["systemctl", "--user", "kill", "--kill-whom=main", "--signal=SIGKILL", unit_name]
        try:
            subprocess.Popen(
                restart_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            logger.info("Requested service restart via systemd: %s", " ".join(restart_cmd))
            return
        except Exception as error:
            logger.warning("Systemd restart request failed; using SIGKILL fallback: %s", error)

        os.kill(os.getpid(), signal.SIGKILL)

    def _service_state(self) -> str:
        """Return current service state for Web UI polling."""
        ts = float(self._restart_requested_at_monotonic or 0.0)
        if ts <= 0.0:
            return "online"

        now = asyncio.get_running_loop().time()
        if (now - ts) <= self._restart_state_ttl_sec:
            return "restarting"
        return "online"

    def _find_user(self, login: str, password: str) -> Optional[Dict[str, Any]]:
        """Return user dict if credentials match."""
        for user in self.users:
            if _constant_eq(str(user.get("login", "")), login) and _constant_eq(str(user.get("password", "")), password):
                return user
        return None

    def _image_action_message(self, image_ref: str, action: str, ok: bool, output: str) -> str:
        """Build a concise dashboard message for image build/rebuild operations."""
        action_name = {
            "build": "build",
            "rebuild": "build --no-cache",
            "update": "update & rebuild",
            "full_update": "full update & rebuild",
        }.get(action, action)
        if ok:
            return f"Image '{image_ref}' {action_name} completed"

        raw = (output or "").strip()
        if not raw:
            return f"Image '{image_ref}' {action_name} failed"

        compact = " ".join(raw.splitlines())
        if len(compact) > 320:
            compact = compact[:317] + "..."
        return f"Image '{image_ref}' {action_name} failed: {compact}"

    def _images_view(self) -> List[Dict[str, Any]]:
        """Return local images annotated with any active background build."""
        with self._image_builds_lock:
            active_builds = {image: dict(build) for image, build in self._image_builds.items()}
        images = []
        for image in self.sandbox_manager.list_local_images():
            row = dict(image)
            build = active_builds.get(str(row.get("image", "")))
            row["build_status"] = "building" if build else "idle"
            row["build_started_at"] = build.get("started_at") if build else None
            row["build_action"] = build.get("action") if build else None
            images.append(row)
        return images

    def _start_image_build(
        self, image_ref: str, action: str, no_cache: bool, pull: bool = False
    ) -> tuple[bool, str]:
        """Start one background build per image and return its accepted state."""
        with self._image_builds_lock:
            if image_ref in self._image_builds:
                return False, f"Image '{image_ref}' is already building"
            self._image_builds[image_ref] = {
                "action": action,
                "started_at": time.time(),
            }

        def build() -> None:
            try:
                ok, output = self.sandbox_manager.build_configured_image(
                    image_ref, no_cache=no_cache, pull=pull
                )
                message = self._image_action_message(image_ref, action, ok, output)
                if ok:
                    logger.info("%s", message)
                else:
                    logger.error("%s", message)
            except Exception:
                logger.exception("Image '%s' %s crashed", image_ref, action)
            finally:
                with self._image_builds_lock:
                    self._image_builds.pop(image_ref, None)

        threading.Thread(target=build, name=f"image-{action}-{image_ref}", daemon=True).start()
        return True, f"Image '{image_ref}' {action} started"

    def _start_full_image_update(self, image_ref: str) -> tuple[bool, str]:
        """Fetch safe image source updates and rebuild one image in the background."""
        with self._image_builds_lock:
            if image_ref in self._image_builds:
                return False, f"Image '{image_ref}' is already building"
            self._image_builds[image_ref] = {
                "action": "full_update",
                "started_at": time.time(),
            }

        def update() -> None:
            try:
                ok, output = self.sandbox_manager.update_configured_image(image_ref)
                message = self._image_action_message(image_ref, "full_update", ok, output)
                if ok:
                    logger.info("%s", message)
                else:
                    logger.error("%s", message)
            except Exception:
                logger.exception("Image '%s' full update & rebuild crashed", image_ref)
            finally:
                with self._image_builds_lock:
                    self._image_builds.pop(image_ref, None)

        threading.Thread(target=update, name=f"image-full-update-{image_ref}", daemon=True).start()
        return True, f"Image '{image_ref}' full update & rebuild started"

    def _mcp_config_target(self) -> tuple[str, int, str]:
        """Return default MCP host, port and token from config."""
        mcp_config = self.config.get("mcp", {})
        host = str(mcp_config.get("bind", "127.0.0.1"))
        port = int(mcp_config.get("port", 30081))
        token = ""
        auth_config = mcp_config.get("auth", {})
        if auth_config.get("mode") == "token":
            tokens = auth_config.get("tokens", [])
            if tokens:
                token = str(tokens[0])
        return host, port, token

    def _resolve_mcp_target(self, server_url: str, token_override: str = "") -> tuple[str, int, str, Optional[str]]:
        """Resolve MCP target from UI URL override or fallback config."""
        cfg_host, cfg_port, cfg_token = self._mcp_config_target()

        token = (token_override or "").strip()
        raw = (server_url or "").strip()
        if not raw:
            return cfg_host, cfg_port, token or cfg_token, None

        try:
            parsed = urlparse(raw if "://" in raw else f"http://{raw}")
            host = (parsed.hostname or "").strip()
            port = parsed.port
        except ValueError:
            return "", 0, "", "server_url must include a valid host and port"
        if parsed.scheme != "http" or parsed.username is not None or parsed.password is not None:
            return "", 0, "", "Use an HTTP MCP endpoint without URL credentials"

        if not host or not port:
            return "", 0, "", "server_url must include host and port"

        return host, int(port), token, None

    async def _require_session(self, sndbx_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
        """Require valid session cookie."""
        session = self.sessions.get(sndbx_session or "")
        if not session:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
        return session

    def _health_checks(self) -> Dict[str, Any]:
        """Collect lightweight system health info."""
        checks: Dict[str, Any] = {
            "docker": {"ok": False, "detail": "unavailable"},
            "kata": {"ok": False, "detail": "unavailable"},
            "webui": {"ok": True, "detail": f"listening on {self.host}:{self.port}"},
        }

        try:
            docker = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=5)
            checks["docker"] = {
                "ok": docker.returncode == 0,
                "detail": "ok" if docker.returncode == 0 else (docker.stderr.strip() or "docker info failed"),
            }
        except Exception as exc:
            checks["docker"] = {"ok": False, "detail": str(exc)}

        shim_path = kata_runtime_paths()["shim"]
        try:
            kata = subprocess.run([str(shim_path), "--version"], capture_output=True, text=True, timeout=5)
            detail = (kata.stdout or "").strip() or "ok"
            if kata.returncode != 0:
                detail = kata.stderr.strip() or "Kata runtime-rs check failed"
            checks["kata"] = {"ok": kata.returncode == 0, "detail": detail}
        except Exception as exc:
            checks["kata"] = {"ok": False, "detail": str(exc)}

        # The Kata shim can exist while Docker runtime registration is missing.
        if checks["kata"]["ok"]:
            try:
                rt = subprocess.run(
                    ["docker", "info", "--format", "{{json .Runtimes}}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                runtimes_text = (rt.stdout or "").strip()
                has_kata_runtime = rt.returncode == 0 and '"kata"' in runtimes_text
                if not has_kata_runtime:
                    checks["kata"] = {
                        "ok": False,
                        "detail": "Kata runtime-rs is installed, but Docker runtime 'kata' is not registered",
                    }
            except Exception as exc:
                checks["kata"] = {
                    "ok": False,
                    "detail": f"failed to verify Docker runtimes: {exc}",
                }

        return checks

    def _containers_view(self) -> List[Dict[str, Any]]:
        """Return dashboard sandbox list with runtime state, SSH port and startup flag."""
        configured = self.config.get("sandboxes", {}).get("items", {})

        ok, items = self.sandbox_manager.list_sandboxes()
        discovered = items if ok else []
        discovered_map: Dict[str, Dict[str, Any]] = {}
        for row in discovered:
            sandbox_id = row.get("sandbox_id", "")
            if sandbox_id:
                discovered_map[sandbox_id] = row

        result: List[Dict[str, Any]] = []
        for sandbox_id, sandbox_cfg in configured.items():
            row = discovered_map.get(sandbox_id, {})
            result.append({
                "sandbox_id": sandbox_id,
                "image": row.get("image") or sandbox_cfg.get("image", ""),
                "status": row.get("status") or "not created",
                "ports": row.get("ports", ""),
                "ssh_port": self.ssh_pool.get(sandbox_id),
                "run_at_startup": bool(sandbox_cfg.get("run_at_startup", False)),
            })

        configured_ids = set(configured.keys())
        for sandbox_id, row in discovered_map.items():
            if sandbox_id in configured_ids:
                continue
            result.append({
                "sandbox_id": sandbox_id,
                "image": row.get("image", ""),
                "status": row.get("status", ""),
                "ports": row.get("ports", ""),
                "ssh_port": self.ssh_pool.get(sandbox_id),
                "run_at_startup": False,
            })

        return result

    def _repair_kata_runtime(self) -> Dict[str, Any]:
        """Repair the supported Kata 4.1 runtime-rs registration using non-interactive sudo."""
        paths = kata_runtime_paths()
        shim_path = paths["shim"]
        config_path = paths["config"]
        default_config = paths["default_config"]
        report: List[str] = []
        if not shim_path.is_file() or not os.access(shim_path, os.X_OK):
            return {
                "ok": False,
                "message": "Kata 4.1 runtime-rs shim is not available",
                "report": [f"missing executable: {shim_path}"],
            }

        shim = subprocess.run([str(shim_path), "--version"], capture_output=True, text=True, timeout=5)
        if shim.returncode != 0:
            return {
                "ok": False,
                "message": "Kata runtime-rs shim is not executable",
                "report": [shim.stderr.strip() or "shim version check failed"],
            }
        report.append((shim.stdout or "").strip())

        current = subprocess.run(
            ["docker", "info", "--format", "{{json .Runtimes}}"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        has_kata = current.returncode == 0 and '"kata"' in (current.stdout or "")
        if has_kata and config_path.is_file():
            report.append("Docker runtime 'kata' and Kata runtime-rs configuration are present")
            return {"ok": True, "message": "Kata runtime is already configured", "report": report}
        if not default_config.is_file():
            return {
                "ok": False,
                "message": "Kata default runtime-rs configuration is missing",
                "report": [*report, f"missing default configuration: {default_config}"],
            }

        repair_cmd = " ".join((
            "set -e;",
            "sudo -n mkdir -p /etc/kata-containers/runtime-rs /etc/docker;",
            f"if [[ ! -f {shlex.quote(str(config_path))} ]]; then sudo -n cp {shlex.quote(str(default_config))} {shlex.quote(str(config_path))}; fi;",
            "if [[ ! -f /etc/docker/daemon.json ]]; then echo '{}' | sudo -n tee /etc/docker/daemon.json >/dev/null; fi;",
            "tmpfile=$(mktemp);",
            f"jq --arg shim {shlex.quote(str(shim_path))} --arg config {shlex.quote(str(config_path))} "
            "'. as $cfg | ($cfg.runtimes // {}) as $r | $cfg + {runtimes: ($r + {kata: {runtimeType: $shim, options: {ConfigPath: $config}}})}' "
            "/etc/docker/daemon.json > \"$tmpfile\";",
            "sudo -n mv \"$tmpfile\" /etc/docker/daemon.json;",
            "sudo -n systemctl reload docker;",
        ))
        attempt = subprocess.run(["bash", "-lc", repair_cmd], capture_output=True, text=True, timeout=30)
        if attempt.returncode != 0:
            detail = ((attempt.stderr or "") + "\n" + (attempt.stdout or "")).strip()
            return {
                "ok": False,
                "message": "Kata runtime repair requires passwordless sudo",
                "report": [*report, detail or "repair command failed"],
            }

        verify = subprocess.run(
            ["docker", "info", "--format", "{{json .Runtimes}}"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if verify.returncode == 0 and '"kata"' in (verify.stdout or "") and config_path.is_file():
            report.append("Kata runtime-rs registration restored")
            return {"ok": True, "message": "Kata runtime repaired successfully", "report": report}
        return {
            "ok": False,
            "message": "Repair completed but Kata runtime is still unavailable",
            "report": report,
        }

    def _read_system_log(self, lines: int = 200) -> Dict[str, Any]:
        """Read recent service logs with user/system journal fallback."""
        limit = max(20, min(2000, int(lines or 200)))
        candidates = [
            ("user", ["journalctl", "--user", "-u", "sndbx", "-n", str(limit), "--no-pager", "-o", "short-iso"]),
            ("system", ["journalctl", "-u", "sndbx", "-n", str(limit), "--no-pager", "-o", "short-iso"]),
        ]

        last_error = "log source unavailable"
        for source, cmd in candidates:
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=6)
            except Exception as exc:
                last_error = str(exc)
                continue

            if proc.returncode == 0:
                return {
                    "ok": True,
                    "source": source,
                    "lines": limit,
                    "text": (proc.stdout or "").rstrip(),
                }

            detail = (proc.stderr or proc.stdout or "").strip()
            if detail:
                last_error = detail

        log_path = self.root_dir / "logs" / "all.log"
        if log_path.exists():
            try:
                text = log_path.read_text(encoding="utf-8")
                rows = text.splitlines()
                return {
                    "ok": True,
                    "source": "file",
                    "lines": limit,
                    "text": "\n".join(rows[-limit:]),
                }
            except Exception as exc:
                last_error = str(exc)

        return {
            "ok": False,
            "source": "none",
            "lines": limit,
            "text": "",
            "error": last_error,
        }

    def _create_app(self) -> FastAPI:
        """Build FastAPI app with auth, status and action endpoints."""
        app = FastAPI(title="sndbx WebUI", docs_url=None, redoc_url=None)

        frontend_dir = self.root_dir / "src" / "webui" / "frontend"

        async def require_admin(session: Dict[str, Any] = Depends(self._require_session)) -> Dict[str, Any]:
            """Return the authenticated session for a privileged action or raise HTTP 403."""
            if "all" not in (session.get("permissions") or []):
                raise HTTPException(status_code=403, detail="Full permissions required")
            return session

        @app.post("/api/auth/login")
        async def login(request: Request, response: Response):
            body = await request.json()
            login_val = str(body.get("login", ""))
            password_val = str(body.get("password", ""))

            user = self._find_user(login_val, password_val)
            if not user:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

            token = self.sessions.create(login=str(user.get("login", "")), permissions=list(user.get("permissions", [])))
            response.set_cookie(
                "sndbx_session",
                token,
                max_age=self.session_ttl,
                httponly=True,
                samesite="strict",
                secure=bool(request.url.scheme == "https"),
            )
            return {"ok": True, "token": token}

        @app.get("/api/auth/me")
        async def auth_me(session: Dict[str, Any] = Depends(self._require_session)):
            return {
                "ok": True,
                "login": session.get("login", ""),
                "permissions": session.get("permissions", []),
            }

        @app.post("/api/auth/logout")
        async def logout(response: Response, sndbx_session: Optional[str] = Cookie(default=None)):
            self.sessions.delete(sndbx_session or "")
            response.delete_cookie("sndbx_session")
            return {"ok": True}

        @app.get("/api/status")
        async def status_endpoint(session: Dict[str, Any] = Depends(self._require_session)):
            health, containers, images = await asyncio.gather(
                asyncio.to_thread(self._health_checks),
                asyncio.to_thread(self._containers_view),
                asyncio.to_thread(self._images_view),
            )
            return {
                "service_state": self._service_state(),
                "health": health,
                "containers": containers,
                "images": images,
                "backups": (
                    await asyncio.to_thread(self.backup_manager.status)
                    if self.backup_manager is not None
                    else {"sandboxes": {}}
                ),
                "session": {
                    "login": session.get("login", ""),
                },
            }

        @app.post("/api/backups/{sandbox_id}/enabled")
        async def backup_enabled(
            sandbox_id: str,
            request: Request,
            session: Dict[str, Any] = Depends(require_admin),
        ):
            if self.settings is None:
                raise HTTPException(status_code=503, detail="Settings runtime unavailable")
            body = await request.json()
            enabled = body.get("enabled")
            if not isinstance(enabled, bool):
                raise HTTPException(status_code=400, detail="enabled must be a boolean")
            if sandbox_id not in self.config.get("sandboxes", {}).get("items", {}):
                raise HTTPException(status_code=404, detail="Unknown sandbox")
            from settings.principals import principal_from_session
            self.settings.apply_backup_enabled(
                sandbox_id, enabled, principal_from_session(session)
            )
            if self.backup_manager is not None:
                self.backup_manager.reconfigure()
                self.backup_manager.notify_config_changed()
            return {"ok": True, "sandbox_id": sandbox_id, "enabled": enabled}

        @app.post("/api/backups/{sandbox_id}/run")
        async def backup_run(
            sandbox_id: str,
            session: Dict[str, Any] = Depends(require_admin),
        ):
            if self.backup_manager is None:
                raise HTTPException(status_code=503, detail="Backup scheduler unavailable")
            result = await self.backup_manager.run_backup_async(sandbox_id)
            return {
                "ok": result.success,
                "archive_type": result.archive_type,
                "archive": result.archive_path.name,
                "size_bytes": result.size_bytes,
                "message": result.message,
            }

        @app.get("/api/monitor")
        def monitor_endpoint(ids: str = "", session: Dict[str, Any] = Depends(self._require_session)):
            requested = [part.strip() for part in str(ids or "").split(",") if part.strip()]
            if not requested:
                requested = list(self.config.get("sandboxes", {}).get("items", {}).keys())
            try:
                return self.monitor.collect(requested)
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error))
            except Exception:
                logger.exception("Runtime monitoring failed")
                raise HTTPException(status_code=500, detail="Runtime monitoring failed")

        @app.get("/api/images")
        async def images_endpoint(session: Dict[str, Any] = Depends(self._require_session)):
            return {
                "images": self._images_view(),
            }

        @app.post("/api/image/{image_ref}/action")
        async def image_action(
            image_ref: str,
            body: ActionRequest,
            session: Dict[str, Any] = Depends(require_admin),
        ):
            action = body.action.strip().lower()
            if action == "build":
                ok, message = self._start_image_build(image_ref, action, no_cache=False)
                return {"ok": ok, "message": message, "building": ok}
            if action == "rebuild":
                ok, message = self._start_image_build(image_ref, "rebuild", no_cache=True)
                return {"ok": ok, "message": message, "building": ok}
            if action == "update":
                ok, message = self._start_image_build(image_ref, "update", no_cache=True, pull=True)
                return {"ok": ok, "message": message, "building": ok}
            if action == "full_update":
                ok, message = self._start_full_image_update(image_ref)
                return {"ok": ok, "message": message, "building": ok}
            raise HTTPException(status_code=400, detail="Unknown image action")

        @app.post("/api/sandbox/{sandbox_id}/action")
        async def sandbox_action(
            sandbox_id: str,
            body: ActionRequest,
            session: Dict[str, Any] = Depends(require_admin),
        ):
            action = body.action.strip().lower()

            if action in ("auto_start_enable", "auto_start_disable"):
                ok, message = await self._run_blocking(
                    sandbox_id,
                    self._set_sandbox_auto_start,
                    sandbox_id,
                    action == "auto_start_enable",
                    session,
                )
                return {"ok": ok, "message": message}

            if action == "start":
                ok, out = await self._run_blocking(
                    sandbox_id, self.sandbox_manager.start_sandbox, sandbox_id
                )
                return {"ok": ok, "message": out}

            if action == "stop":
                ok, out = await self._run_blocking(
                    sandbox_id, self.sandbox_manager.stop_sandbox, sandbox_id
                )
                return {"ok": ok, "message": out}

            if action == "restart":
                ok, out = await self._run_blocking(
                    sandbox_id, self.sandbox_manager.restart_sandbox, sandbox_id
                )
                return {"ok": ok, "message": out}

            if action == "recreate":
                ok, out = await self._run_blocking(
                    sandbox_id, self.sandbox_manager.recreate_sandbox, sandbox_id
                )
                return {"ok": ok, "message": out}

            if action == "ssh_open":
                sandbox_cfg = self.sandbox_manager.sandbox_configs.get(sandbox_id, {})
                authorized_keys = [k for k in sandbox_cfg.get("ssh_keys", []) if isinstance(k, str) and k.strip()]
                ssh_user = str(sandbox_cfg.get("ssh_user", "root")).strip() or "root"
                if not authorized_keys:
                    return {"ok": False, "error": "no_ssh_keys",
                            "message": "No SSH keys configured. Add public keys to ssh_keys in config.json5."}
                status = await self._run_blocking(
                    sandbox_id, self.sandbox_manager.get_status, sandbox_id
                )
                if not status.running:
                    return {"ok": False, "error": "sandbox_not_running",
                            "message": "Sandbox is not running. Start it first."}
                container_ip = await self._run_blocking(
                    sandbox_id, self.sandbox_manager.get_container_ip, sandbox_id
                )
                if not container_ip:
                    return {"ok": False, "error": "no_container_ip",
                            "message": "Could not determine container IP address."}
                if not sandbox_cfg.get("ssh_setup_via_image_hook", False):
                    setup_ok, setup_msg = await self._run_blocking(
                        sandbox_id,
                        self.sandbox_manager.exec_ssh_setup,
                        sandbox_id,
                        authorized_keys,
                    )
                    if not setup_ok:
                        return {"ok": False, "error": "ssh_setup_failed", "message": setup_msg}
                ok, port, err = await self._run_blocking(
                    sandbox_id, self.ssh_pool.open, sandbox_id, container_ip
                )
                if not ok and err == "socat_not_installed":
                    return {
                        "ok": False,
                        "error": err,
                        "message": "Host package 'socat' is not installed. Install it: sudo apt-get update && sudo apt-get install -y socat",
                    }
                return {"ok": ok, "ssh_port": port, "error": err,
                        "message": f"SSH ready. Connect: ssh {ssh_user}@<host> -p {port}" if ok else err}

            if action == "ssh_close":
                ok = await self._run_blocking(
                    sandbox_id, self.ssh_pool.close, sandbox_id
                )
                return {"ok": ok}

            raise HTTPException(status_code=400, detail="Unknown action")

        @app.post("/api/service/restart")
        async def service_restart(session: Dict[str, Any] = Depends(require_admin)):
            self._mark_restarting()
            asyncio.create_task(self._restart_service_soon())
            return {"ok": True, "message": "Service restart scheduled"}

        @app.get("/api/system-log")
        async def system_log(lines: int = 200, session: Dict[str, Any] = Depends(require_admin)):
            return self._read_system_log(lines)

        @app.post("/api/runtime/kata/repair")
        async def repair_kata_runtime(session: Dict[str, Any] = Depends(require_admin)):
            return self._repair_kata_runtime()

        def _ensure_sandbox_running(sandbox_id: str) -> bool:
            """Ensure a configured sandbox is running before opening a console."""
            status = self.sandbox_manager.get_status(sandbox_id)
            if status.running:
                return True
            ok, output = self.sandbox_manager.start_sandbox(sandbox_id)
            if not ok:
                logger.error(
                    "Could not start sandbox '%s' for console: %s",
                    sandbox_id,
                    output,
                )
                return False
            return self.sandbox_manager.get_status(sandbox_id).running

        self._ensure_sandbox_running = _ensure_sandbox_running

        @app.websocket("/ws/console/{sandbox_id}")
        async def ws_console(websocket: WebSocket, sandbox_id: str):
            """Interactive shell bridge to sandbox container via PTY and docker exec."""
            # Must accept before any close/send in Starlette.
            await websocket.accept()

            token = websocket.cookies.get("sndbx_session", "")
            session = self.sessions.get(token)
            if not session:
                logger.warning("ws_console: invalid/missing session cookie for sandbox '%s'", sandbox_id)
                await websocket.send_text("\r\n[sndbx] Authentication required. Please log in again.\r\n")
                await websocket.close(code=4001)
                return

            permissions = session.get("permissions", []) or []
            if "all" not in permissions:
                logger.warning(
                    "ws_console: session '%s' lacks full permissions for sandbox '%s'",
                    session.get("login", "?"),
                    sandbox_id,
                )
                await websocket.send_text(
                    "\r\n[sndbx] Full permissions are required to open a console.\r\n"
                )
                await websocket.close(code=4001)
                return

            # Ensure sandbox is running before opening terminal session.
            logger.info("ws_console: ensuring sandbox '%s' is running", sandbox_id)
            if not await self._run_blocking(
                sandbox_id, self._ensure_sandbox_running, sandbox_id
            ):
                logger.warning("ws_console: could not start sandbox '%s'", sandbox_id)
                await websocket.send_text("\r\n[sndbx] Unable to start sandbox for console session.\r\n")
                await websocket.close(code=1011)
                return

            logger.info("ws_console: sandbox '%s' ready, opening PTY", sandbox_id)

            master_fd, slave_fd = pty.openpty()
            # Raw mode on the host PTY master: disable host-side echo and line
            # processing so only the container PTY handles them (prevents double echo).
            tty.setraw(master_fd)
            prompt = f"[sndbx:{sandbox_id}] \\u@\\h:\\w\\$ "
            proc = subprocess.Popen(
                [
                    "docker",
                    "exec",
                    "-it",   # allocate TTY inside container → cursor keys, mc, vim work
                    "-e",
                    "TERM=xterm-256color",
                    "-e",
                    f"PS1={prompt}",
                    f"sndbx-{sandbox_id}",
                    "bash",
                    "-lc",
                    "exec bash -i",
                ],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
                close_fds=True,
            )
            os.close(slave_fd)

            loop = asyncio.get_running_loop()
            output_queue: asyncio.Queue[Optional[bytes]] = asyncio.Queue()

            def _on_fd_readable() -> None:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    data = b""
                if data:
                    output_queue.put_nowait(data)
                else:
                    output_queue.put_nowait(None)

            loop.add_reader(master_fd, _on_fd_readable)

            async def _forward_output() -> None:
                while True:
                    chunk = await output_queue.get()
                    if chunk is None:
                        break
                    await websocket.send_text(chunk.decode("utf-8", errors="replace"))

            async def _forward_input() -> None:
                while True:
                    message = await websocket.receive_text()
                    # Resize message from FitAddon: {"type":"resize","cols":N,"rows":N}
                    try:
                        msg = json.loads(message)
                        if isinstance(msg, dict) and msg.get("type") == "resize":
                            cols = max(1, int(msg.get("cols", 80)))
                            rows = max(1, int(msg.get("rows", 24)))
                            fcntl.ioctl(master_fd, termios.TIOCSWINSZ,
                                        struct.pack("HHHH", rows, cols, 0, 0))
                            if proc.poll() is None:
                                proc.send_signal(signal.SIGWINCH)
                            continue
                    except (json.JSONDecodeError, ValueError, OSError):
                        pass
                    os.write(master_fd, message.encode("utf-8", errors="replace"))

            try:
                await websocket.send_text(f"\r\n[sndbx] Console connected to sandbox '{sandbox_id}'.\r\n")
                await asyncio.gather(_forward_output(), _forward_input())
            except WebSocketDisconnect:
                pass
            except Exception:
                pass
            finally:
                try:
                    loop.remove_reader(master_fd)
                except Exception:
                    pass
                try:
                    os.close(master_fd)
                except Exception:
                    pass
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        proc.kill()

        @app.get("/api/mcp/connect-info")
        async def mcp_connect_info(request: Request, session: Dict[str, Any] = Depends(self._require_session)):
            mcp_config = self.config.get("mcp", {})
            bind_host = str(mcp_config.get("bind", "127.0.0.1"))
            port = int(mcp_config.get("port", 30081))
            request_host = str(request.url.hostname or "").strip()

            default_host = request_host
            if default_host in ("", "0.0.0.0", "::", "[::]"):
                default_host = bind_host
            if default_host in ("0.0.0.0", "::", "[::]"):
                default_host = "127.0.0.1"

            return {
                "host": bind_host,
                "port": port,
                "default_host": default_host,
                "default_url": f"http://{default_host}:{port}",
            }

        @app.get("/api/mcp/tools")
        async def mcp_get_tools(session: Dict[str, Any] = Depends(self._require_session)):
            host, port, token = self._mcp_config_target()
            client = MCPClient(host, port, token=token)
            return await client.get_tools()

        @app.post("/api/mcp/tools")
        async def mcp_get_tools_proxy(body: MCPToolsRequest, session: Dict[str, Any] = Depends(require_admin)):
            host, port, token, error = self._resolve_mcp_target(body.server_url, body.token)
            if error:
                return {"error": error}

            client = MCPClient(host, port, token=token)
            return await client.get_tools()

        @app.post("/api/mcp/call")
        async def mcp_call(body: MCPCallRequest, session: Dict[str, Any] = Depends(require_admin)):
            host, port, token, error = self._resolve_mcp_target(body.server_url, body.token)
            if error:
                return {"error": error}

            client = MCPClient(host, port, token=token)
            request_obj = body.request if isinstance(body.request, dict) and body.request else {
                "jsonrpc": "2.0",
                "id": 1,
                "method": body.method,
                "params": body.params,
            }
            result = await client.call_tool(request_obj)
            return result

        if self.settings is not None:
            from aiset.asgi import create_asgi_app
            from settings.principals import principal_from_session

            @app.get("/api/settings/documents")
            async def settings_documents(
                session: Dict[str, Any] = Depends(self._require_session),
            ):
                return {"ok": True, "documents": self.settings.document_catalog()}

            async def settings_principal(scope):
                request = Request(scope)
                token = request.cookies.get("sndbx_session") or ""
                return principal_from_session(self.sessions.get(token))

            app.mount(
                "/api/settings",
                create_asgi_app(
                    self.settings.service,
                    base="/api/settings",
                    principal_from_scope=settings_principal,
                ),
            )

        # Serve frontend last so API routes take priority.
        app.mount("/", StaticFiles(directory=str(frontend_dir), html=True), name="frontend")

        return app

    async def _ssh_expiry_loop(self) -> None:
        """Release SSH forwarders whose session TTL has expired."""
        while True:
            try:
                await asyncio.sleep(60)
                self.ssh_pool.expire_stale()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.warning("SSH session expiry sweep failed: %s", error)

    async def start(self) -> None:
        """Run uvicorn server."""
        cfg = uvicorn.Config(
            self.app,
            host=self.host,
            port=self.port,
            log_level="info",
            access_log=False,
        )
        self._server = uvicorn.Server(cfg)

        async def _mark_started() -> None:
            while self._server is not None and not self._server.started and not self._server.should_exit:
                await asyncio.sleep(0.05)
            if self._server is not None and self._server.started:
                self.started_event.set()

        asyncio.create_task(_mark_started())
        if self.ssh_pool.session_ttl_seconds > 0:
            self._ssh_expiry_task = asyncio.create_task(
                self._ssh_expiry_loop(), name="sndbx-ssh-expiry"
            )
        await self._server.serve()

    async def stop(self) -> None:
        """Request graceful shutdown."""
        if self._ssh_expiry_task is not None:
            self._ssh_expiry_task.cancel()
            self._ssh_expiry_task = None
        if self._server is not None:
            self._server.should_exit = True
