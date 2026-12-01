"""Per-VM incremental backup scheduler for local image directories."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import posixpath
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from logging_utils import get_logger

logger = get_logger("backup")


class BackupError(Exception):
    """Backup configuration or execution error."""

    def __init__(self, message: str) -> None:
        """Store the original error message for later logging."""
        super().__init__(message)
        self.message = message


@dataclass
class BackupSettings:
    """Validated per-sandbox backup settings."""

    enabled: bool
    interval_hours: int = 24
    full_every: int = 7
    directory: str = "./backup"
    daily_at_utc: str = ""
    min_free_gib: int = 50
    warn_vm_data_gib: int = 50
    retention_count: int = 3
    include_scripts_and_external_files: bool = False
    script: str = ""

    @classmethod
    def from_config(cls, value: Any, defaults: Any = None) -> "BackupSettings":
        """Parse and validate a `backup` configuration block.

        input: raw config value (typically None or dict)
        output: BackupSettings instance with safe defaults
        """
        if defaults is not None and not isinstance(defaults, dict):
            raise BackupError("backup defaults must be an object")
        if value is not None and not isinstance(value, dict):
            raise BackupError("backup must be an object")
        vm_has_daily = isinstance(value, dict) and "daily_at_utc" in value
        vm_has_interval = isinstance(value, dict) and "interval_hours" in value
        if vm_has_daily and vm_has_interval:
            raise BackupError("backup.daily_at_utc and backup.interval_hours cannot both be set")
        if isinstance(defaults, dict) and "daily_at_utc" in defaults and "interval_hours" in defaults:
            raise BackupError("backup.daily_at_utc and backup.interval_hours cannot both be set in defaults")
        merged: Dict[str, Any] = {
            "enabled": False,
            "interval_hours": 24,
            "full_every": 7,
            "directory": "./backup",
            "daily_at_utc": "",
            "min_free_gib": 50,
            "warn_vm_data_gib": 50,
            "retention_count": 3,
            "include_scripts_and_external_files": False,
            "script": "",
        }
        if isinstance(defaults, dict):
            if "daily_at_utc" in defaults or "interval_hours" in defaults:
                merged.pop("daily_at_utc", None)
                merged.pop("interval_hours", None)
            merged.update(defaults)
        if isinstance(value, dict):
            if "daily_at_utc" in value or "interval_hours" in value:
                merged.pop("daily_at_utc", None)
                merged.pop("interval_hours", None)
            merged.update(value)
        merged.setdefault("interval_hours", 24)
        merged.setdefault("daily_at_utc", "")

        value = merged

        enabled = value.get("enabled", False)
        if not isinstance(enabled, bool):
            raise BackupError("backup.enabled must be a boolean")

        interval_hours = value.get("interval_hours", 24)
        if not isinstance(interval_hours, int) or isinstance(interval_hours, bool):
            raise BackupError("backup.interval_hours must be a positive integer")
        if interval_hours <= 0:
            raise BackupError("backup.interval_hours must be a positive integer")

        full_every = value.get("full_every", 7)
        if not isinstance(full_every, int) or isinstance(full_every, bool):
            raise BackupError("backup.full_every must be a positive integer")
        if full_every <= 0:
            raise BackupError("backup.full_every must be a positive integer")

        directory = value.get("directory", "./backup")
        if not isinstance(directory, str) or not directory.strip():
            raise BackupError("backup.directory must be a non-empty string")
        daily_at_utc = value.get("daily_at_utc", "")
        if not isinstance(daily_at_utc, str) or (
            daily_at_utc and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", daily_at_utc)
        ):
            raise BackupError("backup.daily_at_utc must be HH:MM in UTC")
        min_free_gib = value.get("min_free_gib", 50)
        warn_vm_data_gib = value.get("warn_vm_data_gib", 50)
        retention_count = value.get("retention_count", 3)
        for name, raw in (
            ("backup.min_free_gib", min_free_gib),
            ("backup.warn_vm_data_gib", warn_vm_data_gib),
        ):
            if not isinstance(raw, int) or isinstance(raw, bool) or raw < 0:
                raise BackupError(f"{name} must be a non-negative integer")
        if (
            not isinstance(retention_count, int)
            or isinstance(retention_count, bool)
            or retention_count < 1
        ):
            raise BackupError("backup.retention_count must be a positive integer")
        include_portable = value.get("include_scripts_and_external_files", False)
        if not isinstance(include_portable, bool):
            raise BackupError("backup.include_scripts_and_external_files must be a boolean")
        script = value.get("script", "")
        if not isinstance(script, str):
            raise BackupError("backup.script must be a string")
        if script and (Path(script).is_absolute() or ".." in Path(script).parts):
            raise BackupError("backup.script must be relative to the image directory")
        return cls(
            enabled=enabled,
            interval_hours=interval_hours,
            full_every=full_every,
            directory=directory.strip(),
            daily_at_utc=daily_at_utc,
            min_free_gib=min_free_gib,
            warn_vm_data_gib=warn_vm_data_gib,
            retention_count=retention_count,
            include_scripts_and_external_files=include_portable,
            script=script.strip(),
        )


@dataclass
class BackupJob:
    """One configured backup target."""

    sandbox_id: str
    local_image_id: str
    settings: BackupSettings
    source_dir: Path
    backup_dir: Path
    next_run: float


@dataclass
class PortableSource:
    """One read-only source exposed to an isolated backup writer."""

    kind: str
    name: str
    host_path: Path
    guest_path: str


@dataclass
class BackupResult:
    """Outcome of a single backup run."""

    archive_type: str
    archive_path: Path
    snapshot_path: Path
    size_bytes: int
    duration_seconds: float
    success: bool
    message: str = ""


_LOCAL_IMAGE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def is_safe_local_image_id(local_image_id: Any) -> bool:
    """Return True when the value is a safe directory-name component."""
    if not isinstance(local_image_id, str):
        return False
    text = local_image_id.strip()
    if not text or text in {".", ".."}:
        return False
    if any(sep in text for sep in ("/", "\\")):
        return False
    if "\x00" in text:
        return False
    return bool(_LOCAL_IMAGE_ID_PATTERN.match(text))


def _archive_basename(local_image_id: str, archive_type: str, now: datetime) -> str:
    """Build the archive file name from a local id, type, and timestamp.

    The fractional suffix gives collision-free names within the same second.
    """
    stamp = now.strftime("%Y-%m-%dT%H%M%S")
    suffix = f".{now.microsecond // 1000:03d}Z"
    return f"{local_image_id}-{stamp}{suffix}-{archive_type}.tar.gz"


def _resolve_unique_basename(
    backup_dir: Path,
    local_image_id: str,
    archive_type: str,
    start: datetime,
) -> str:
    """Return a non-colliding archive basename within the backup directory."""
    candidate = _archive_basename(local_image_id, archive_type, start)
    if not (backup_dir / candidate).exists():
        return candidate
    base_dt = start
    for attempt in range(1, 1000):
        candidate_dt = base_dt + timedelta(milliseconds=attempt)
        candidate = _archive_basename(local_image_id, archive_type, candidate_dt)
        if not (backup_dir / candidate).exists():
            return candidate
    raise BackupError("could not allocate a unique archive name")


def _read_timestamp_from_name(name: str, local_image_id: str) -> Optional[datetime]:
    """Parse the UTC timestamp from an existing archive file name."""
    prefix = f"{local_image_id}-"
    suffix = ".tar.gz"
    if not name.startswith(prefix) or not name.endswith(suffix):
        return None
    stamp = name[len(prefix):-len(suffix)]
    parts = stamp.rsplit("-", 1)
    if len(parts) != 2:
        return None
    if parts[1] not in {"full", "incremental"}:
        return None
    raw = parts[0]
    if not raw.endswith("Z"):
        return None
    body = raw[:-1]
    if "." in body:
        base, frac = body.split(".", 1)
        try:
            milliseconds = int(frac[:3].ljust(3, "0")[:3])
        except ValueError:
            return None
    else:
        base = body
        milliseconds = 0
    try:
        parsed = datetime.strptime(base, "%Y-%m-%dT%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return parsed + timedelta(milliseconds=milliseconds)


class BackupManager:
    """Schedules and runs GNU tar incremental backups for local images.

    input: sndbx config dict and root_dir path
    output: tar archives and snapshot files under backup/<local_image_id>/
    """

    def __init__(
        self,
        config: Dict[str, Any],
        root_dir: str,
        sandbox_manager: Any,
        tar_binary: Optional[str] = None,
        backup_helper_path: Optional[str] = None,
        backup_state_root: str = "/var/lib/sndbx-backup",
        config_provider: Any = None,
    ) -> None:
        """Store config, resolved root, and sandbox manager reference."""
        self.config = config or {}
        root = str(self.config.get("root") or root_dir or "").strip() or root_dir
        self.root_dir = Path(root).resolve()
        self.images_dir = self.root_dir / "images"
        self.backup_root = self.root_dir / "backup"
        self.config_provider = config_provider
        self.sandbox_manager = sandbox_manager
        self.tar_binary = tar_binary
        self.backup_helper_path = backup_helper_path
        self.backup_state_root = Path(backup_state_root)
        self._jobs: Dict[str, BackupJob] = {}
        self._running: Dict[str, asyncio.Lock] = {}
        self._rejected: Dict[str, str] = {}
        self._rejected_locks: Dict[str, str] = {}
        self._shared_sandboxes: Dict[str, List[str]] = {}
        self._last_results: Dict[str, BackupResult] = {}
        self._size_cache: Dict[str, Tuple[float, int, Optional[str]]] = {}
        self._wake_event = asyncio.Event()

    @property
    def jobs(self) -> Dict[str, BackupJob]:
        """Return the currently scheduled backup jobs."""
        return dict(self._jobs)

    def _resolve_backup_root(self, configured: str) -> Path:
        """Resolve the configured backup root without traversing symlinks."""
        expanded = Path(configured).expanduser()
        root = expanded if expanded.is_absolute() else self.root_dir / expanded
        current = Path(root.anchor) if root.is_absolute() else Path.cwd()
        for part in root.parts[1:] if root.is_absolute() else root.parts:
            current = current / part
            if current.exists() and current.is_symlink():
                raise BackupError("backup directory path may not contain symbolic links")
        resolved = root.resolve()
        if resolved == self.root_dir or self.root_dir not in resolved.parents:
            if not expanded.is_absolute():
                raise BackupError("relative backup directory must stay below the sndbx root")
        if root.exists() and root.is_symlink():
            raise BackupError("backup directory may not be a symbolic link")
        return resolved

    @staticmethod
    def _initial_next_run(settings: BackupSettings) -> float:
        """Return the first monotonic deadline for an interval or UTC calendar job."""
        if not settings.daily_at_utc:
            return time.monotonic()
        hour, minute = (int(part) for part in settings.daily_at_utc.split(":"))
        now = datetime.now(timezone.utc)
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return time.monotonic() + (target - now).total_seconds()

    def _next_run_after(self, job: BackupJob, result_time: float) -> float:
        """Return the next deadline after a completed scheduled attempt."""
        if not job.settings.daily_at_utc:
            return result_time + job.settings.interval_hours * 3600
        hour, minute = (int(part) for part in job.settings.daily_at_utc.split(":"))
        now = datetime.now(timezone.utc)
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return result_time + (target - now).total_seconds()

    def _free_space_error(self, job: BackupJob) -> Optional[str]:
        """Return an actionable blocking message when the destination reserve is too low."""
        threshold = job.settings.min_free_gib * 1024**3
        probe = job.backup_dir
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            free = shutil.disk_usage(probe).free
        except OSError as error:
            return f"cannot measure backup destination space: {error}"
        if free < threshold:
            return (
                f"insufficient backup space at {job.backup_dir}: "
                f"{free} bytes free, {threshold} bytes required"
            )
        return None

    def _uses_root_helper(self, job: BackupJob) -> bool:
        """Return whether a job targets the one root helper's provisioned store."""
        expected = (self.root_dir / "backup" / job.local_image_id).resolve()
        return bool(self.backup_helper_path) and job.backup_dir == expected

    def _directory_bytes(self, path: Path) -> int:
        """Return allocated host bytes below a real directory without following links."""
        if not path.is_dir() or path.is_symlink():
            raise OSError(f"source is not a real directory: {path}")
        total = 0
        seen: set[Tuple[int, int]] = set()
        pending = [path]
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    inode = (info.st_dev, info.st_ino)
                    if entry.is_symlink() or inode in seen:
                        continue
                    seen.add(inode)
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    elif stat.S_ISREG(info.st_mode):
                        total += info.st_blocks * 512
        return total

    def _directory_bytes_reader(self, path: Path) -> int:
        """Measure a foreign-owned tree in an isolated, read-only Docker reader."""
        command = [
            "docker", "run", "--rm", "--pull=never", "--log-driver", "none",
            "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--cap-add", "DAC_OVERRIDE", "--security-opt", "no-new-privileges",
            "--pids-limit", "32", "--memory", "128m",
            "--mount", f"type=bind,src={path},dst=/input,readonly",
            "--entrypoint", "/usr/bin/du", "ubuntu:22.04",
            "--summarize", "--block-size=1", "/input",
        ]
        completed = subprocess.run(
            command, capture_output=True, text=True, timeout=120, check=False
        )
        if completed.returncode != 0:
            raise OSError(completed.stderr.strip() or "isolated directory reader failed")
        raw = completed.stdout.split(None, 1)[0]
        return int(raw)

    def _portable_sources(self, job: BackupJob) -> List[PortableSource]:
        """Return the whole image and approved external bind sources for portable backup."""
        sources = [PortableSource("image", "image", job.source_dir, "/input/image")]
        sandbox_cfg = self.config.get("sandboxes", {}).get("items", {}).get(job.sandbox_id, {})
        external_index = 0
        for row in sandbox_cfg.get("shared_directories", []):
            if not isinstance(row, dict):
                raise BackupError("portable backup has an invalid shared directory")
            host_path = Path(str(row.get("host_path") or "")).expanduser()
            if not host_path.is_absolute() or not host_path.exists():
                if not row.get("required", True):
                    continue
                raise BackupError(f"required portable source is missing: {host_path}")
            resolved = host_path.resolve()
            if resolved == job.source_dir or job.source_dir in resolved.parents:
                continue
            external_index += 1
            guest_path = str(row.get("guest_path") or "")
            if not guest_path.startswith("/"):
                raise BackupError("portable source guest path must be absolute")
            sources.append(PortableSource(
                "external",
                f"external-{external_index}",
                resolved,
                guest_path,
            ))
        return sources

    @staticmethod
    def _portable_archive_basename(local_image_id: str, current: datetime) -> str:
        """Return a collision-free portable full archive name."""
        return f"{local_image_id}-{current.strftime('%Y-%m-%dT%H%M%S')}.{current.microsecond // 1000:03d}Z-portable.tar.gz"

    def _portable_manifest(
        self,
        job: BackupJob,
        sources: List[PortableSource],
    ) -> Dict[str, Any]:
        """Build the restore manifest without copying unrelated host configuration."""
        sandbox_cfg = self.config.get("sandboxes", {}).get("items", {}).get(job.sandbox_id, {})
        return {
            "format": "sndbx-portable-vm-backup",
            "version": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "sandbox_id": job.sandbox_id,
            "local_image_id": job.local_image_id,
            "image_ref": sandbox_cfg.get("image"),
            "allowed_symlink_roots": self._portable_guest_roots(job),
            "root_registration": {
                "run_at_startup": False,
                "backup": {
                    "enabled": job.settings.enabled,
                    **(
                        {"interval_hours": job.settings.interval_hours}
                        if not job.settings.daily_at_utc
                        else {"daily_at_utc": job.settings.daily_at_utc}
                    ),
                    "full_every": job.settings.full_every,
                    "directory": job.settings.directory,
                    "min_free_gib": job.settings.min_free_gib,
                    "warn_vm_data_gib": job.settings.warn_vm_data_gib,
                    "retention_count": job.settings.retention_count,
                    "include_scripts_and_external_files": True,
                    "script": job.settings.script,
                },
            },
            "sources": [
                {
                    "kind": source.kind,
                    "name": source.name,
                    "guest_path": source.guest_path,
                    "archive_path": source.name,
                }
                for source in sources
            ],
        }

    def _portable_guest_roots(self, job: BackupJob) -> List[str]:
        """Return guest mount roots whose absolute symlinks are valid inside this VM."""
        sandbox_cfg = self.config.get("sandboxes", {}).get("items", {}).get(job.sandbox_id, {})
        roots: List[str] = []
        for row in sandbox_cfg.get("shared_directories", []):
            if not isinstance(row, dict):
                continue
            host = Path(str(row.get("host_path") or "")).expanduser()
            try:
                resolved = host.resolve()
            except OSError:
                continue
            if resolved == job.source_dir or job.source_dir in resolved.parents:
                guest = str(row.get("guest_path") or "")
                if guest.startswith("/") and guest not in roots:
                    roots.append(guest)
        return roots

    def _run_portable_backup(
        self,
        job: BackupJob,
        *,
        current: datetime,
        cancel_event: Optional[threading.Event],
    ) -> BackupResult:
        """Create and publish one cold, isolated, self-contained archive."""
        started = time.monotonic()
        was_running = False
        name = self._portable_archive_basename(job.local_image_id, current)
        final_path = job.backup_dir / name
        temp_path = job.backup_dir / f".{name}.part"
        outcome: Optional[BackupResult] = None
        try:
            status = self.sandbox_manager.get_status(job.sandbox_id)
            was_running = bool(status.running)
            if was_running:
                ok, message = self.sandbox_manager.stop_sandbox(job.sandbox_id)
                if not ok:
                    raise BackupError(f"could not stop VM for cold backup: {message}")
            sources = self._portable_sources(job)
            script = (
                job.source_dir / job.settings.script
                if job.settings.script
                else self.root_dir / "scripts" / "portable_vm_backup.sh"
            )
            if not script.is_file() or script.is_symlink():
                raise BackupError(f"portable backup script is missing or unsafe: {script}")
            with tempfile.NamedTemporaryFile(
                mode="w", prefix=".sndbx-manifest-", suffix=".json",
                dir=job.backup_dir, encoding="utf-8", delete=False,
            ) as handle:
                manifest_path = Path(handle.name)
                json.dump(self._portable_manifest(job, sources), handle, sort_keys=True)
                handle.write("\n")
            command = [
                "docker", "run", "--rm", "--pull=never", "--log-driver", "none",
                "--network", "none", "--read-only", "--cap-drop", "ALL",
                "--cap-add", "DAC_OVERRIDE",
                "--security-opt", "no-new-privileges", "--pids-limit", "128",
                "--memory", "1g", "--cpus", "1",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=16m",
                "--mount", f"type=bind,src={manifest_path},dst=/input/manifest.json,readonly",
                "--mount", f"type=bind,src={script},dst=/input/backup.sh,readonly",
            ]
            for source in sources:
                if source.kind == "image":
                    command.extend(["--mount", f"type=bind,src={source.host_path},dst=/input/image,readonly"])
                else:
                    command.extend([
                        "--mount",
                        f"type=bind,src={source.host_path},dst=/input/{source.name},readonly",
                    ])
            command += ["--entrypoint", "/bin/bash", "ubuntu:22.04", "/input/backup.sh"]
            with temp_path.open("wb") as output:
                process = subprocess.Popen(
                    command, stdout=output, stderr=subprocess.PIPE, start_new_session=True
                )
                deadline = time.monotonic() + 3600
                while process.poll() is None:
                    if cancel_event is not None and cancel_event.is_set():
                        self._terminate_process(process)
                        raise BackupError("portable backup cancelled")
                    if time.monotonic() >= deadline:
                        self._terminate_process(process)
                        raise BackupError("portable backup timed out")
                    time.sleep(0.05)
                stderr = process.communicate()[1].decode("utf-8", errors="replace").strip()
                if process.returncode != 0:
                    raise BackupError(f"portable writer failed: {stderr or process.returncode}")
            manifest_path.unlink(missing_ok=True)
            self._verify_portable_archive(
                temp_path, sources, self._portable_guest_roots(job)
            )
            if temp_path.stat().st_size == 0:
                raise BackupError("portable writer produced an empty archive")
            with temp_path.open("rb") as handle:
                os.fsync(handle.fileno())
            temp_path.replace(final_path)
            self._prune_portable_archives(job, final_path)
            size = final_path.stat().st_size
            outcome = BackupResult(
                archive_type="portable",
                archive_path=final_path,
                snapshot_path=Path(),
                size_bytes=size,
                duration_seconds=time.monotonic() - started,
                success=True,
            )
        except (BackupError, OSError, subprocess.SubprocessError) as error:
            outcome = BackupResult(
                archive_type="portable",
                archive_path=final_path,
                snapshot_path=Path(),
                size_bytes=0,
                duration_seconds=time.monotonic() - started,
                success=False,
                message=str(error),
            )
        finally:
            temp_path.unlink(missing_ok=True)
            manifest = job.backup_dir.glob(".sndbx-manifest-*")
            for path in manifest:
                path.unlink(missing_ok=True)
            if was_running:
                ok, message = self.sandbox_manager.start_sandbox(job.sandbox_id)
                if not ok:
                    logger.error("Could not resume sandbox %s after backup: %s", job.sandbox_id, message)
                    if outcome is not None:
                        outcome.success = False
                        outcome.message = f"{outcome.message}; could not resume VM: {message}".lstrip("; ")
        return outcome or BackupResult(
            archive_type="portable",
            archive_path=final_path,
            snapshot_path=Path(),
            size_bytes=0,
            duration_seconds=time.monotonic() - started,
            success=False,
            message="portable backup did not produce a result",
        )

    def _verify_portable_archive(
        self,
        path: Path,
        sources: List[PortableSource],
        allowed_guest_roots: List[str],
    ) -> None:
        """Verify required members and reject links or special files in a portable archive."""
        import tarfile

        with tarfile.open(path, mode="r:gz") as archive:
            required = {"manifest.json", "image"}
            required.update(source.name for source in sources if source.kind == "external")
            found: set[str] = set()
            for member in archive:
                parts = Path(member.name).parts
                if not parts or member.name.startswith("/") or ".." in parts:
                    raise BackupError(f"unsafe archive member: {member.name}")
                if member.issym() or member.islnk():
                    target = Path(member.linkname)
                    if member.islnk() and (target.is_absolute() or ".." in target.parts):
                        raise BackupError(f"unsafe archive hard link: {member.name}")
                    if (
                        member.issym()
                        and target.is_absolute()
                        and not (
                            any(
                                target == Path(root) or Path(root) in target.parents
                                for root in allowed_guest_roots
                            )
                            or target == Path("/usr")
                            or Path("/usr") in target.parents
                            or target == Path("/tmp")
                            or Path("/tmp") in target.parents
                        )
                    ):
                        raise BackupError(f"unsafe archive symlink: {member.name}")
                    if member.issym() and not target.is_absolute():
                        normalized = Path(posixpath.normpath(str(Path(member.name).parent / target)))
                        if normalized == Path("..") or ".." in normalized.parts:
                            raise BackupError(f"archive symlink escapes portable root: {member.name}")
                if member.isdev() or member.isfifo():
                    raise BackupError(f"unsafe archive special file: {member.name}")
                if parts:
                    found.add(parts[0])
            missing = sorted(required - found)
            if missing:
                raise BackupError(f"portable archive is missing: {', '.join(missing)}")

    def _prune_portable_archives(self, job: BackupJob, keep: Path) -> None:
        """Retain the configured number of verified portable archives."""
        archives = sorted(
            job.backup_dir.glob(f"{job.local_image_id}-*-portable.tar.gz"),
            key=lambda path: path.stat().st_mtime_ns,
        )
        for old in archives[:-max(1, job.settings.retention_count)]:
            if old != keep:
                old.unlink()

    def reconfigure(self) -> None:
        """Re-parse the current config and update the schedule.

        input: none (reads self.config)
        output: updated self._jobs / self._rejected maps and _shared_sandboxes
        """
        if self.config_provider is not None:
            self.config = self.config_provider()
        items = self.config.get("sandboxes", {}).get("items", {}) or {}
        global_defaults = self.config.get("backup", {}) or {}
        new_jobs: Dict[str, BackupJob] = {}
        new_shared: Dict[str, List[str]] = {}
        canonical_by_image: Dict[str, str] = {}
        canonical_settings: Dict[str, BackupSettings] = {}
        self._rejected.clear()
        self._rejected_locks.clear()

        for sandbox_id, sandbox_cfg in items.items():
            backup_value = sandbox_cfg.get("backup")
            try:
                settings = BackupSettings.from_config(backup_value, global_defaults)
            except BackupError as error:
                self._rejected[sandbox_id] = error.message
                logger.warning(
                    "Sandbox '%s': invalid backup settings: %s",
                    sandbox_id,
                    error.message,
                )
                continue

            if not settings.enabled:
                continue

            local_image_id = self._resolve_local_image_id(sandbox_id, sandbox_cfg)
            if not local_image_id:
                self._rejected[sandbox_id] = "no local image directory available for this sandbox"
                logger.warning(
                    "Sandbox '%s': backup is enabled but no images/<id> directory was found",
                    sandbox_id,
                )
                continue

            canonical_id = canonical_by_image.get(local_image_id)
            if canonical_id is not None:
                canonical = canonical_settings.get(local_image_id)
                if canonical != settings:
                    self._rejected[sandbox_id] = (
                        f"conflicting backup schedule with sandbox '{canonical_id}' "
                        f"using same images/{local_image_id}"
                    )
                    logger.warning(
                        "Sandbox '%s': backup is enabled but sandbox '%s' already targets "
                        "images/%s with a different schedule; rejecting this conflicting schedule",
                        sandbox_id,
                        canonical_id,
                        local_image_id,
                    )
                    continue
                new_shared.setdefault(local_image_id, [canonical_id]).append(sandbox_id)
                logger.info(
                    "Sandbox '%s' shares the backup schedule of sandbox '%s' for images/%s; "
                    "no extra job will be scheduled",
                    sandbox_id,
                    canonical_id,
                    local_image_id,
                )
                continue

            source_dir = (self.images_dir / local_image_id).resolve()
            try:
                backup_root = self._resolve_backup_root(settings.directory)
                backup_dir = (backup_root / local_image_id).resolve()
                if backup_dir == backup_root or backup_root not in backup_dir.parents:
                    raise BackupError("backup directory escapes configured root")
                if backup_dir.exists() and backup_dir.is_symlink():
                    raise BackupError("per-VM backup directory may not be a symbolic link")
            except BackupError as error:
                self._rejected[sandbox_id] = error.message
                logger.warning("Sandbox '%s': invalid backup destination: %s", sandbox_id, error)
                continue

            previous = self._jobs.get(sandbox_id)
            next_run = (
                previous.next_run
                if previous and previous.settings == settings and previous.backup_dir == backup_dir
                else self._initial_next_run(settings)
            )
            new_jobs[sandbox_id] = BackupJob(
                sandbox_id=sandbox_id,
                local_image_id=local_image_id,
                settings=settings,
                source_dir=source_dir,
                backup_dir=backup_dir,
                next_run=next_run,
            )
            canonical_by_image[local_image_id] = sandbox_id
            canonical_settings[local_image_id] = settings

        self._jobs = new_jobs
        self._shared_sandboxes = new_shared

    @property
    def shared_sandboxes(self) -> Dict[str, List[str]]:
        """Return sandboxes that share a backup schedule by `local_image_id`."""
        return {image: list(ids) for image, ids in self._shared_sandboxes.items()}

    def _chain_metadata_path(self, job: BackupJob) -> Path:
        """Return the per-image chain metadata file path."""
        return job.backup_dir / f"{job.local_image_id}.chain.json"

    def _adopt_published_generations(self, job: BackupJob) -> bool:
        """Adopt helper generations whose archive and snapshot were published."""
        pattern = f".{job.local_image_id}-*.generation.json"
        changed = False
        try:
            journals = sorted(job.backup_dir.glob(pattern))
        except OSError:
            return False
        for journal in journals:
            try:
                payload = json.loads(journal.read_text(encoding="utf-8"))
                name = payload.get("archive")
                archive_type = payload.get("archive_type")
            except (OSError, json.JSONDecodeError, AttributeError):
                continue
            if (
                not isinstance(name, str)
                or archive_type not in {"full", "incremental"}
                or Path(name).name != name
            ):
                continue
            archive = job.backup_dir / name
            try:
                valid_archive = (
                    not archive.is_symlink()
                    and archive.is_file()
                    and archive.stat().st_size > 0
                )
            except OSError:
                valid_archive = False
            if not valid_archive:
                continue
            if self._chain_contains(job, name):
                continue
            self._update_chain_metadata(job, archive, archive_type)
            changed = True
        return changed

    def _chain_contains(self, job: BackupJob, archive_name: str) -> bool:
        """Return whether the chain metadata already contains one archive."""
        try:
            payload = json.loads(self._chain_metadata_path(job).read_text(encoding="utf-8"))
            archives = payload.get("archives", [])
        except (OSError, json.JSONDecodeError, AttributeError):
            return False
        return isinstance(archives, list) and archive_name in archives

    def _recover_pending_direct_generation(self, job: BackupJob) -> Optional[str]:
        """Complete an interrupted direct archive/snapshot publication."""
        pending_path = job.backup_dir / f".{job.local_image_id}.pending.json"
        if not pending_path.exists():
            return None
        try:
            payload = json.loads(pending_path.read_text(encoding="utf-8"))
            name = payload["archive"]
            archive_type = payload["archive_type"]
            temp_name = payload["temp"]
            work_name = payload["work_snapshot"]
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            return "invalid pending backup generation"
        names = (name, temp_name, work_name)
        if any(
            not isinstance(value, str) or Path(value).name != value
            for value in names
        ):
            return "unsafe pending backup generation"
        if archive_type not in {"full", "incremental"}:
            return "invalid pending backup generation type"
        final_path = job.backup_dir / str(name)
        temp_path = job.backup_dir / str(temp_name)
        work_snapshot = job.backup_dir / str(work_name)
        snapshot_path = job.backup_dir / f"{job.local_image_id}.snar"
        try:
            if temp_path.exists() and not final_path.exists():
                temp_path.replace(final_path)
            if work_snapshot.exists():
                work_snapshot.replace(snapshot_path)
            if not final_path.is_file() or final_path.stat().st_size <= 0:
                return "pending generation is missing its archive"
            if not snapshot_path.is_file():
                return "pending generation is missing its snapshot"
            self._update_chain_metadata(job, final_path, archive_type)
            pending_path.unlink()
        except OSError as error:
            return f"could not recover pending generation: {error}"
        return None

    def _update_chain_metadata(
        self,
        job: BackupJob,
        archive_path: Path,
        archive_type: str,
    ) -> None:
        """Record the latest successful archive in the chain metadata file."""
        metadata_path = self._chain_metadata_path(job)
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        payload = {
            "local_image_id": job.local_image_id,
            "last_full": None,
            "last_incremental": None,
            "archives": [],
        }
        if metadata_path.exists():
            try:
                payload.update(json.loads(metadata_path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                pass
        if archive_type == "full":
            payload["last_full"] = {
                "archive": archive_path.name,
                "timestamp": timestamp,
            }
            payload["last_incremental"] = None
            payload["archives"] = [archive_path.name]
        else:
            payload["last_incremental"] = {
                "archive": archive_path.name,
                "timestamp": timestamp,
            }
            archives = payload.get("archives")
            if not isinstance(archives, list):
                archives = [archive_path.name]
            else:
                archives.append(archive_path.name)
            payload["archives"] = archives
        tmp = metadata_path.with_name(metadata_path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(metadata_path)
        except OSError as error:
            logger.warning(
                "Could not update chain metadata for images/%s: %s",
                job.local_image_id,
                error,
            )

    def _resolve_local_image_id(self, sandbox_id: str, sandbox_cfg: Dict[str, Any]) -> Optional[str]:
        """Resolve a safe local image id for a configured sandbox."""
        configured = str(sandbox_cfg.get("local_image_id", "")).strip()
        if configured:
            if not is_safe_local_image_id(configured):
                return None
            configured_path = self.images_dir / configured
            if (
                configured_path.is_dir()
                and not configured_path.is_symlink()
                and configured_path.resolve().parent == self.images_dir.resolve()
            ):
                return configured

        image_ref = str(sandbox_cfg.get("image", "")).strip()
        if image_ref and self.sandbox_manager is not None:
            try:
                resolved = self.sandbox_manager._local_image_id_for_ref(image_ref)
            except Exception:
                resolved = None
            if resolved and is_safe_local_image_id(resolved):
                return resolved

        return None

    def list_enabled_jobs(self) -> List[BackupJob]:
        """Return currently enabled backup jobs."""
        return list(self._jobs.values())

    def notify_config_changed(self) -> None:
        """Wake the scheduler so committed backup settings apply immediately."""
        self._wake_event.set()

    def status(self) -> Dict[str, Any]:
        """Return cached VM size and backup health data for the dashboard."""
        items = self.config.get("sandboxes", {}).get("items", {}) or {}
        rows: Dict[str, Any] = {}
        now = time.monotonic()
        for sandbox_id, sandbox_cfg in items.items():
            raw = sandbox_cfg.get("backup")
            try:
                job = self._jobs.get(sandbox_id)
                settings = (
                    job.settings
                    if job is not None
                    else BackupSettings.from_config(raw, self.config.get("backup", {}) or {})
                )
                local_id = self._resolve_local_image_id(sandbox_id, sandbox_cfg)
                if not local_id:
                    if not settings.enabled:
                        rows[sandbox_id] = {
                            "sandbox_id": sandbox_id,
                            "enabled": False,
                            "portable": False,
                            "schedule": (
                                f"{settings.daily_at_utc} UTC"
                                if settings.daily_at_utc
                                else f"every {settings.interval_hours} hours"
                            ),
                            "source_bytes": 0,
                            "source_error": None,
                            "warnings": [],
                        }
                        continue
                    raise BackupError("no local image directory available")
                source_dir = (self.images_dir / local_id).resolve()
                destination = self._resolve_backup_root(settings.directory) / local_id
                cached = self._size_cache.get(sandbox_id)
                source_error: Optional[str]
                if cached and now - cached[0] < 60:
                    source_bytes, source_error = cached[1], cached[2]
                else:
                    try:
                        source_bytes = self._directory_bytes(source_dir)
                        source_error = None
                    except OSError as error:
                        try:
                            source_bytes = self._directory_bytes_reader(source_dir)
                            source_error = None
                        except (OSError, subprocess.SubprocessError, ValueError) as reader_error:
                            source_bytes = 0
                            source_error = f"{error}; isolated reader: {reader_error}"
                    self._size_cache[sandbox_id] = (now, source_bytes, source_error)
                archives = [
                    path for path in destination.glob(f"{local_id}-*.tar.gz")
                    if path.is_file() and not path.name.startswith(".")
                ] if destination.is_dir() else []
                last_archive = max(archives, key=lambda path: path.stat().st_mtime_ns, default=None)
                archive_bytes = sum(path.stat().st_size for path in archives)
                probe = destination
                while not probe.exists() and probe != probe.parent:
                    probe = probe.parent
                try:
                    free_bytes: Optional[int] = shutil.disk_usage(probe).free
                    free_error = None
                except OSError as error:
                    free_bytes = None
                    free_error = str(error)
                last_result = self._last_results.get(sandbox_id)
                warnings = []
                if (
                    source_error is None
                    and source_bytes > settings.warn_vm_data_gib * 1024**3
                ):
                    warnings.append("vm_too_large")
                if settings.enabled and (
                    free_bytes is None or free_bytes < settings.min_free_gib * 1024**3
                ):
                    warnings.append("backup_space_low")
                if source_error is not None or free_error is not None:
                    warnings.append("backup_measure_failed")
                rows[sandbox_id] = {
                    "sandbox_id": sandbox_id,
                    "enabled": settings.enabled,
                    "portable": settings.include_scripts_and_external_files,
                    "schedule": (
                        f"{settings.daily_at_utc} UTC"
                        if settings.daily_at_utc
                        else f"every {settings.interval_hours} hours"
                    ),
                    "destination": str(destination),
                    "source_bytes": source_bytes if source_error is None else None,
                    "source_error": source_error,
                    "vm_size_threshold_bytes": settings.warn_vm_data_gib * 1024**3,
                    "free_bytes": free_bytes,
                    "free_error": free_error,
                    "min_free_bytes": settings.min_free_gib * 1024**3,
                    "last_archive": last_archive.name if last_archive else None,
                    "last_archive_bytes": last_archive.stat().st_size if last_archive else 0,
                    "total_archive_bytes": archive_bytes,
                    "next_run": (
                        datetime.fromtimestamp(
                            time.time() + max(0.0, job.next_run - now), timezone.utc
                        ).isoformat()
                        if job
                        else None
                    ),
                    "last_result": (
                        {
                            "success": last_result.success,
                            "message": last_result.message,
                            "archive_type": last_result.archive_type,
                            "size_bytes": last_result.size_bytes,
                            "duration_seconds": round(last_result.duration_seconds, 2),
                        }
                        if last_result
                        else None
                    ),
                    "warnings": warnings,
                }
            except (BackupError, OSError, ValueError) as error:
                rows[sandbox_id] = {
                    "sandbox_id": sandbox_id,
                    "enabled": bool(isinstance(raw, dict) and raw.get("enabled")),
                    "warnings": ["backup_invalid"],
                    "error": str(error),
                }
        return {"sandboxes": rows}

    def _ensure_within_backup_dir(self, path: Path, backup_dir: Path) -> None:
        """Raise BackupError when the path escapes the backup directory."""
        try:
            resolved = path.resolve()
        except OSError as error:
            raise BackupError(f"could not resolve path: {error}")
        if backup_dir not in resolved.parents:
            raise BackupError("archive path escapes backup directory")

    def _run_root_backup_helper(
        self,
        local_image_id: str,
        archive_type: str,
        archive_basename: str,
        cancel_event: Optional[threading.Event] = None,
    ) -> Optional[str]:
        """Run the pre-authorized helper that archives guest-owned files as root."""
        command = [
            "sudo",
            "-n",
            self.backup_helper_path,
            local_image_id,
            archive_type,
            archive_basename,
        ]
        try:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            started = time.monotonic()
            while process.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    self._terminate_process(process)
                    process.communicate()
                    return "root backup helper cancelled"
                if time.monotonic() - started >= 3600:
                    self._terminate_process(process)
                    process.communicate()
                    return "root backup helper timed out"
                time.sleep(0.01)
            stdout, stderr = process.communicate()
        except OSError as error:
            return f"could not start root backup helper: {error}"
        if process.returncode == 0:
            return None
        detail = (stderr or stdout or "").strip()
        return (
            f"root backup helper failed: {detail or f'exit code {process.returncode}'}. "
            "Install or update it with ./install_backup_acl_helper.sh <service-user>"
        )

    @staticmethod
    def _terminate_process(process: subprocess.Popen) -> None:
        """Terminate a child, escalating once after a bounded wait."""
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, 15)
        except (ProcessLookupError, PermissionError):
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, 9)
            except (ProcessLookupError, PermissionError):
                process.kill()
            process.wait(timeout=5)

    def run_backup(
        self,
        sandbox_id: str,
        *,
        now: Optional[datetime] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> BackupResult:
        """Create one backup archive synchronously for a sandbox.

        input: sandbox_id and optional override `now` for tests
        output: BackupResult describing the run
        """
        job = self._jobs.get(sandbox_id)
        if not job:
            return BackupResult(
                archive_type="",
                archive_path=Path(),
                snapshot_path=Path(),
                size_bytes=0,
                duration_seconds=0.0,
                success=False,
                message=f"sandbox '{sandbox_id}' has no enabled backup job",
            )

        if not job.source_dir.is_dir():
            result = BackupResult(
                archive_type="",
                archive_path=Path(),
                snapshot_path=Path(),
                size_bytes=0,
                duration_seconds=0.0,
                success=False,
                message=f"source directory missing: {job.source_dir}",
            )
            self._last_results[sandbox_id] = result
            return result

        try:
            job.backup_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            return BackupResult(
                archive_type="",
                archive_path=Path(),
                snapshot_path=Path(),
                size_bytes=0,
                duration_seconds=0.0,
                success=False,
                message=f"could not create backup dir: {error}",
            )
        space_error = self._free_space_error(job)
        if space_error is not None:
            result = BackupResult(
                archive_type="portable" if job.settings.include_scripts_and_external_files else "",
                archive_path=Path(),
                snapshot_path=Path(),
                size_bytes=0,
                duration_seconds=0.0,
                success=False,
                message=space_error,
            )
            self._last_results[sandbox_id] = result
            return result

        if job.settings.include_scripts_and_external_files:
            operation_lock = getattr(type(self.sandbox_manager), "operation_lock", None)
            if operation_lock is None:
                result = self._run_portable_backup(
                    job,
                    current=now or datetime.now(timezone.utc),
                    cancel_event=cancel_event,
                )
            else:
                with operation_lock(self.sandbox_manager, job.sandbox_id):
                    result = self._run_portable_backup(
                        job,
                        current=now or datetime.now(timezone.utc),
                        cancel_event=cancel_event,
                    )
            self._last_results[sandbox_id] = result
            return result

        uses_helper = self._uses_root_helper(job)
        if not uses_helper:
            recovery_error = self._recover_pending_direct_generation(job)
            if recovery_error is not None:
                return BackupResult(
                    archive_type="",
                    archive_path=Path(),
                    snapshot_path=Path(),
                    size_bytes=0,
                    duration_seconds=0.0,
                    success=False,
                    message=recovery_error,
                )
        else:
            self._adopt_published_generations(job)

        snapshot_path = (
            self.backup_state_root / job.local_image_id / f"{job.local_image_id}.snar"
            if uses_helper
            else job.backup_dir / f"{job.local_image_id}.snar"
        )
        if not uses_helper:
            self._ensure_within_backup_dir(snapshot_path, job.backup_dir)

        archive_type = self._decide_archive_type(job, now)
        current = now or datetime.now(timezone.utc)
        archive_basename = _resolve_unique_basename(
            job.backup_dir,
            job.local_image_id,
            archive_type,
            current,
        )
        final_path = job.backup_dir / archive_basename
        self._ensure_within_backup_dir(final_path, job.backup_dir)

        if uses_helper:
            started = time.monotonic()
            helper_error = self._run_root_backup_helper(
                job.local_image_id,
                archive_type,
                archive_basename,
                cancel_event,
            )
            duration = time.monotonic() - started
            size = 0
            if helper_error is None:
                try:
                    archive = final_path.lstat()
                except OSError as error:
                    helper_error = f"could not verify backup helper archive: {error}"
                else:
                    if not stat.S_ISREG(archive.st_mode) or archive.st_size == 0:
                        helper_error = "backup helper did not publish a nonempty regular archive"
                    else:
                        size = archive.st_size
            if helper_error is not None:
                return BackupResult(
                    archive_type=archive_type,
                    archive_path=final_path,
                    snapshot_path=snapshot_path,
                    size_bytes=0,
                    duration_seconds=duration,
                    success=False,
                    message=helper_error,
                )
            self._adopt_published_generations(job)
            self._update_chain_metadata(job, final_path, archive_type)
            return BackupResult(
                archive_type=archive_type,
                archive_path=final_path,
                snapshot_path=snapshot_path,
                size_bytes=size,
                duration_seconds=duration,
                success=True,
                message="",
            )

        work_snapshot = job.backup_dir / f".{job.local_image_id}.snar.work"
        self._ensure_within_backup_dir(work_snapshot, job.backup_dir)

        if archive_type == "full":
            if work_snapshot.exists():
                try:
                    work_snapshot.unlink()
                except OSError:
                    pass
        else:
            if not snapshot_path.exists():
                return BackupResult(
                    archive_type="full",
                    archive_path=final_path,
                    snapshot_path=snapshot_path,
                    size_bytes=0,
                    duration_seconds=0.0,
                    success=False,
                    message="missing snapshot for incremental backup",
                )
            try:
                shutil.copy2(snapshot_path, work_snapshot)
            except OSError as error:
                return BackupResult(
                    archive_type=archive_type,
                    archive_path=final_path,
                    snapshot_path=snapshot_path,
                    size_bytes=0,
                    duration_seconds=0.0,
                    success=False,
                    message=f"could not stage snapshot: {error}",
                )

        temp_path = final_path.with_name(final_path.name + ".tmp")
        self._ensure_within_backup_dir(temp_path, job.backup_dir)

        tar_bin = self.tar_binary or "tar"
        cmd: List[str] = [
            tar_bin,
            "--create",
            "--gzip",
            f"--listed-incremental={str(work_snapshot)}",
            f"--file={str(temp_path)}",
            "-C",
            str(job.source_dir.parent),
            job.source_dir.name,
        ]

        started = time.monotonic()
        try:
            timed_out = False
            cancelled = False
            if cancel_event is None:
                try:
                    completed = subprocess.run(
                        cmd, capture_output=True, text=True, timeout=3600, check=False
                    )
                    returncode = completed.returncode
                    stdout, stderr = completed.stdout, completed.stderr
                except subprocess.TimeoutExpired:
                    timed_out = True
                    returncode, stdout, stderr = 1, "", "tar command timed out"
            else:
                process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )
                while process.poll() is None:
                    if cancel_event.is_set():
                        cancelled = True
                        self._terminate_process(process)
                        break
                    if time.monotonic() - started >= 3600:
                        timed_out = True
                        self._terminate_process(process)
                        break
                    time.sleep(0.01)
                stdout, stderr = process.communicate()
                returncode = process.returncode
        except OSError as error:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass
            if work_snapshot.exists():
                try:
                    work_snapshot.unlink()
                except OSError:
                    pass
            duration = time.monotonic() - started
            return BackupResult(
                archive_type=archive_type,
                archive_path=final_path,
                snapshot_path=snapshot_path,
                size_bytes=0,
                duration_seconds=duration,
                success=False,
                message=f"could not run tar: {error}",
            )

        duration = time.monotonic() - started
        if cancelled or timed_out or returncode != 0:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass
            if work_snapshot.exists():
                try:
                    work_snapshot.unlink()
                except OSError:
                    pass
            stderr = (stderr or "").strip()
            return BackupResult(
                archive_type=archive_type,
                archive_path=final_path,
                snapshot_path=snapshot_path,
                size_bytes=0,
                duration_seconds=duration,
                success=False,
                message=(
                    "tar command cancelled"
                    if cancelled
                    else "tar command timed out"
                    if timed_out
                    else f"tar failed: {stderr or 'no stderr'}"
                ),
            )

        pending_path = job.backup_dir / f".{job.local_image_id}.pending.json"
        pending_payload = {
            "archive": final_path.name,
            "archive_type": archive_type,
            "temp": temp_path.name,
            "work_snapshot": work_snapshot.name,
        }
        try:
            pending_tmp = pending_path.with_name(pending_path.name + ".tmp")
            pending_tmp.write_text(json.dumps(pending_payload), encoding="utf-8")
            pending_tmp.replace(pending_path)
        except OSError as error:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass
            if work_snapshot.exists():
                try:
                    work_snapshot.unlink()
                except OSError:
                    pass
            return BackupResult(
                archive_type=archive_type,
                archive_path=final_path,
                snapshot_path=snapshot_path,
                size_bytes=0,
                duration_seconds=duration,
                success=False,
                message=f"could not finalize archive: {error}",
            )

        recovery_error = self._recover_pending_direct_generation(job)
        if recovery_error is not None:
            return BackupResult(
                archive_type=archive_type,
                archive_path=final_path,
                snapshot_path=snapshot_path,
                size_bytes=0,
                duration_seconds=duration,
                success=False,
                message=recovery_error,
            )
        size = final_path.stat().st_size if final_path.exists() else 0
        return BackupResult(
            archive_type=archive_type,
            archive_path=final_path,
            snapshot_path=snapshot_path,
            size_bytes=size,
            duration_seconds=duration,
            success=True,
            message="",
        )

    def _decide_archive_type(self, job: BackupJob, now: Optional[datetime] = None) -> str:
        """Return 'full' or 'incremental' for the next archive.

        input: backup job and the reference time of this run
        output: archive type string
        """
        snapshot = job.backup_dir / f"{job.local_image_id}.snar"
        if not self._uses_root_helper(job) and not snapshot.exists():
            return "full"
        if self._uses_root_helper(job):
            marker = job.backup_dir / f".{job.local_image_id}.generation.json"
            try:
                payload = json.loads(marker.read_text(encoding="utf-8"))
                matching_archive = job.backup_dir / str(payload.get("archive", ""))
                if (
                    not isinstance(payload.get("archive"), str)
                    or matching_archive.is_symlink()
                    or not matching_archive.is_file()
                    or matching_archive.stat().st_size <= 0
                    or not str(payload.get("snapshot_sha256", "")).strip()
                ):
                    return "full"
            except (OSError, json.JSONDecodeError, AttributeError):
                return "full"

        latest_full = self._latest_full_timestamp(job)
        if latest_full is None:
            return "full"
        metadata_path = self._chain_metadata_path(job)
        if metadata_path.exists():
            try:
                payload = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return "full"
            archives = payload.get("archives") if isinstance(payload, dict) else None
            if isinstance(archives, list):
                for name in archives:
                    path = job.backup_dir / str(name)
                    if (
                        Path(str(name)).name != str(name)
                        or path.is_symlink()
                        or not path.is_file()
                        or path.stat().st_size <= 0
                    ):
                        return "full"

        reference = now or datetime.now(timezone.utc)
        elapsed_intervals = int(
            (reference - latest_full).total_seconds() // (job.settings.interval_hours * 3600)
        )
        if elapsed_intervals >= job.settings.full_every:
            return "full"
        return "incremental"

    def _latest_full_timestamp(self, job: BackupJob) -> Optional[datetime]:
        """Return the timestamp of the latest successful full archive."""
        metadata_path = self._chain_metadata_path(job)
        if metadata_path.exists():
            try:
                payload = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = None
            if isinstance(payload, dict):
                entry = payload.get("last_full")
                if isinstance(entry, dict):
                    name = entry.get("archive")
                    archive = job.backup_dir / str(name)
                    if (
                        isinstance(name, str)
                        and archive.is_file()
                        and not archive.is_symlink()
                        and archive.stat().st_size > 0
                    ):
                        return _read_timestamp_from_name(name, job.local_image_id)

        latest_full: Optional[datetime] = None
        for entry in job.backup_dir.iterdir():
            if not entry.is_file():
                continue
            stamp = _read_timestamp_from_name(entry.name, job.local_image_id)
            if stamp is None:
                continue
            if not entry.name.endswith("-full.tar.gz"):
                continue
            if latest_full is None or stamp > latest_full:
                latest_full = stamp
        return latest_full

    async def run_backup_async(self, sandbox_id: str) -> BackupResult:
        """Run a backup with a per-image lock so concurrent calls are no-ops."""
        job = self._jobs.get(sandbox_id)
        if not job:
            return BackupResult(
                archive_type="",
                archive_path=Path(),
                snapshot_path=Path(),
                size_bytes=0,
                duration_seconds=0.0,
                success=False,
                message=f"sandbox '{sandbox_id}' has no enabled backup job",
            )
        lock_key = job.local_image_id
        lock = self._running.setdefault(lock_key, asyncio.Lock())
        if lock.locked():
            return BackupResult(
                archive_type="",
                archive_path=Path(),
                snapshot_path=Path(),
                size_bytes=0,
                duration_seconds=0.0,
                success=False,
                message="another backup is already running for this image",
            )
        try:
            async with lock:
                cancel_event = threading.Event()
                task = asyncio.create_task(
                    asyncio.to_thread(
                        self.run_backup, sandbox_id, cancel_event=cancel_event
                    )
                )
                try:
                    return await task
                except asyncio.CancelledError:
                    cancel_event.set()
                    try:
                        await asyncio.wait_for(asyncio.shield(task), timeout=10)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        pass
                    raise
        finally:
            if not lock.locked():
                self._running.pop(lock_key, None)

    async def run_loop(self) -> None:
        """Background loop that executes jobs on their configured intervals."""
        while True:
            try:
                self.reconfigure()
            except Exception as error:
                logger.warning("Backup reconfigure failed: %s", error)

            now = time.monotonic()
            sleep_for: Optional[float] = None
            for sandbox_id, job in list(self._jobs.items()):
                interval_seconds = job.settings.interval_hours * 3600
                wait = job.next_run - now
                if wait <= 0:
                    await self._run_and_reschedule(job, interval_seconds, now)
                    now = time.monotonic()
                    continue
                if sleep_for is None or wait < sleep_for:
                    sleep_for = wait

            if sleep_for is None:
                sleep_for = 60.0
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=sleep_for)
                self._wake_event.clear()
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise

    async def _run_and_reschedule(self, job: BackupJob, interval_seconds: float, now: float) -> None:
        """Run one backup and update the next-run timestamp."""
        result = await self.run_backup_async(job.sandbox_id)
        self._last_results[job.sandbox_id] = result
        if result.success:
            logger.info(
                "Backup ok: type=%s image=%s archive=%s size=%d duration=%.2fs",
                result.archive_type,
                job.local_image_id,
                result.archive_path.name,
                result.size_bytes,
                result.duration_seconds,
            )
        else:
            logger.warning(
                "Backup failed: image=%s message=%s",
                job.local_image_id,
                result.message or "unknown error",
            )
        job.next_run = self._next_run_after(job, now)

    def shutdown(self) -> None:
        """Clean up internal state on shutdown."""
        self._jobs.clear()
        self._running.clear()
        self._shared_sandboxes.clear()
        self._rejected.clear()
        self._rejected_locks.clear()


def find_tar_binary() -> Optional[str]:
    """Return the path to a verified GNU tar binary or None.

    output: resolved tar path with confirmed `GNU tar` support, or None
    """
    candidate = shutil.which("tar")
    if not candidate:
        return None
    try:
        completed = subprocess.run(
            [candidate, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    output = (completed.stdout or "") + (completed.stderr or "")
    if "GNU tar" not in output:
        return None
    return candidate