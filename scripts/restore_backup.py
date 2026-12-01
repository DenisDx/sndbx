#!/usr/bin/env python3
"""Restore one sndbx portable VM archive into a clean checkout."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import posixpath
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "aiset" / "src"))
from aiset.jsonsrc import Document  # noqa: E402


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def safe_members(
    archive: tarfile.TarFile,
    allowed_guest_roots: list[str],
) -> list[tarfile.TarInfo]:
    """Validate all members before extraction and reject dangerous links/special files."""
    members = archive.getmembers()
    names = {member.name for member in members}
    for member in members:
        path = Path(member.name)
        if not member.name or path.is_absolute() or ".." in path.parts:
            raise ValueError(f"unsafe archive path: {member.name}")
        if member.ischr() or member.isblk() or member.isfifo():
            raise ValueError(f"unsafe special file: {member.name}")
        if member.issym() or member.islnk():
            target = Path(member.linkname)
            if member.islnk() and (target.is_absolute() or ".." in target.parts):
                raise ValueError(f"unsafe archive hard link: {member.name}")
            if member.issym() and target.is_absolute() and not (
                any(
                    target == Path(root) or Path(root) in target.parents
                    for root in allowed_guest_roots
                )
                or target == Path("/usr")
                or Path("/usr") in target.parents
                or target == Path("/tmp")
                or Path("/tmp") in target.parents
            ):
                raise ValueError(f"unsafe archive symlink: {member.name}")
            resolved = path.parent / target if member.issym() else target
            if member.issym() and not target.is_absolute():
                normalized = Path(posixpath.normpath(str(resolved)))
                if normalized == Path("..") or ".." in normalized.parts:
                    raise ValueError(f"archive symlink escapes portable root: {member.name}")
            if member.islnk() and str(resolved) not in names and not any(
                name == str(resolved) or name.startswith(str(resolved) + "/")
                for name in names
            ):
                raise ValueError(f"archive link has no in-archive target: {member.name}")
    link_dirs = [Path(member.name) for member in members if member.issym()]
    for member in members:
        path = Path(member.name)
        if any(path != link and link in path.parents for link in link_dirs):
            raise ValueError(f"archive writes through a symlink: {member.name}")
    return members


def copy_tree(source: Path, target: Path) -> None:
    """Move a validated extracted tree while preserving its metadata."""
    if target.exists() or target.is_symlink():
        raise ValueError(f"restore target already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    os.rename(source, target)


def remap_overlay(image_dir: Path, manifest: dict[str, Any], external_root: Path) -> None:
    """Replace portable external source paths in the restored overlay."""
    overlay_path = image_dir / "sndbx.overlay.json5"
    if not overlay_path.is_file():
        raise ValueError("portable image is missing sndbx.overlay.json5")
    original = overlay_path.read_text(encoding="utf-8")
    document = Document(original)
    by_guest = {
        row["guest_path"]: row["name"]
        for row in manifest["sources"]
        if row.get("kind") == "external"
    }
    matched: set[str] = set()
    sandbox_pointer = f"/sandboxes/items/{manifest['sandbox_id']}"
    sandbox_node = document.find(sandbox_pointer)
    if sandbox_node is None:
        raise ValueError("overlay does not define the archived sandbox")
    replacements: list[tuple[int, int, str]] = []
    rows = document.find(f"{sandbox_pointer}/shared_directories")
    if rows is None:
        raise ValueError("overlay is missing shared_directories")
    for index, item in enumerate(rows.items):
        guest_pointer = f"{sandbox_pointer}/shared_directories/{index}/guest_path"
        guest_node = document.find(guest_pointer)
        guest = document.stored_value(guest_node) if guest_node is not None else None
        if guest in by_guest:
            host_node = document.find(f"{sandbox_pointer}/shared_directories/{index}/host_path")
            if host_node is None:
                raise ValueError("overlay external row is missing host_path")
            replacements.append((
                host_node.start,
                host_node.end,
                json.dumps(str(external_root / by_guest[guest])),
            ))
            matched.add(guest)
    if matched != set(by_guest):
        raise ValueError("overlay does not match every archived external source")
    for start, end, value in sorted(replacements, reverse=True):
        original = original[:start] + value + original[end:]
    overlay_path.write_text(original, encoding="utf-8")


def register_sandbox(root: Path, manifest: dict[str, Any]) -> Path:
    """Add the archived sandbox to the root registry using private backup output."""
    config_path = root / "config.json5"
    original = config_path.read_text(encoding="utf-8")
    document = Document(original)
    items_node = document.find("/sandboxes/items")
    if items_node is None:
        raise ValueError("config.json5 has no /sandboxes/items object")
    items = document.stored_value(items_node)
    sandbox_id = manifest["sandbox_id"]
    if sandbox_id in items:
        raise ValueError(f"sandbox is already registered: {sandbox_id}")
    insertion_at = items_node.end - 1
    before = original[:insertion_at].rstrip()
    separator = "" if before.endswith("{") or before.endswith(",") else ","
    base_indent = document.line_indent(items_node.start)
    value = json.dumps(manifest["root_registration"], indent=2)
    value = value.replace("\n", "\n" + base_indent + "  ")
    member = (
        f"{separator}\n{base_indent}  {json.dumps(sandbox_id)}: {value}"
    )
    updated = original[:insertion_at] + member + "\n" + base_indent + original[insertion_at:]
    backup_path = config_path.with_name("config.json5.pre-portable-restore.bak")
    if backup_path.exists():
        raise ValueError(f"registration rollback file already exists: {backup_path}")
    config_path.write_text(updated, encoding="utf-8")
    backup_path.write_text(original, encoding="utf-8")
    return backup_path


def restore(args: argparse.Namespace) -> None:
    """Validate and restore one archive; roll back registration on failure."""
    if os.geteuid() != 0 and not args.no_start:
        raise ValueError("run the trusted restore command with sudo to preserve numeric ownership")
    archive_path = Path(args.archive).resolve()
    root = Path(args.root).resolve()
    if not archive_path.is_file():
        raise ValueError(f"archive is missing: {archive_path}")
    if not (root / "config.json5").is_file():
        raise ValueError("root is not an sndbx checkout")
    existing = {path.name for path in (root / "images").iterdir() if path.is_dir()}
    allowed_existing = {"default_sandbox_1", "mcp_toolbox_1"}
    if not allowed_existing.issubset(existing):
        raise ValueError("target is missing the two Git-distributed demo images")

    with tarfile.open(archive_path, mode="r:gz") as archive:
        manifest_member = archive.getmember("manifest.json")
        if manifest_member.size > 1024 * 1024:
            raise ValueError("portable manifest exceeds 1 MiB")
        manifest = json.load(archive.extractfile(manifest_member))  # type: ignore[arg-type]
        if (
            manifest.get("format") != "sndbx-portable-vm-backup"
            or manifest.get("version") != 1
        ):
            raise ValueError("not a supported sndbx portable backup")
        allowed_guest_roots = manifest.get("allowed_symlink_roots", [])
        if (
            not isinstance(allowed_guest_roots, list)
            or any(not isinstance(root, str) or not root.startswith("/") for root in allowed_guest_roots)
        ):
            raise ValueError("portable manifest has invalid guest symlink roots")
        members = safe_members(archive, allowed_guest_roots)
        sandbox_id = str(manifest.get("sandbox_id") or "")
        local_id = str(manifest.get("local_image_id") or "")
        if not SAFE_ID.fullmatch(sandbox_id) or not SAFE_ID.fullmatch(local_id):
            raise ValueError("unsafe sandbox or local image identifier")
        image_target = root / "images" / local_id
        if image_target.exists():
            raise ValueError(f"image directory already exists: {image_target}")
        if any(path.name == sandbox_id for path in (root / "images").iterdir()):
            raise ValueError("sandbox-specific target already exists")
        if not args.no_start:
            existing_container = subprocess.run(
                ["docker", "ps", "-aq", "--filter", f"name=^/sndbx-{sandbox_id}$"],
                capture_output=True,
                text=True,
                check=False,
            )
            if existing_container.returncode != 0 or existing_container.stdout.strip():
                raise ValueError(f"Docker container conflict for {sandbox_id}")
        expected = {"manifest.json", "image"}
        expected.update(
            row["name"] for row in manifest.get("sources", [])
            if row.get("kind") == "external"
        )
        top = {member.name.split("/", 1)[0] for member in members}
        if not expected.issubset(top):
            raise ValueError("archive is missing required portable members")
        with tempfile.TemporaryDirectory(prefix=".sndbx-portable-", dir=root) as temporary:
            stage = Path(temporary)
            subprocess.run(
                [
                    "tar", "--extract", "--gzip",
                    *(
                        ["--same-owner"]
                        if os.geteuid() == 0
                        else []
                    ),
                    "--same-permissions",
                    "--acls", "--xattrs", "--numeric-owner",
                    f"--file={archive_path}", f"--directory={stage}",
                ],
                check=True,
            )
            restored_image = stage / "image"
            remap_root = root / "external" / local_id
            remap_overlay(restored_image, manifest, remap_root)
            registration_backup: Path | None = None
            moved_external: list[Path] = []
            try:
                copy_tree(restored_image, image_target)
                for row in manifest["sources"]:
                    if row.get("kind") != "external":
                        continue
                    destination = remap_root / row["name"]
                    copy_tree(stage / row["name"], destination)
                    moved_external.append(destination)
                registration_backup = register_sandbox(root, manifest)
                subprocess.run(
                    [str(root / "venv" / "bin" / "python"), "-m", "compileall", "-q",
                     str(root / "src")],
                    check=True,
                )
                previous_cwd = os.getcwd()
                sys.path.insert(0, str(root / "src"))
                os.chdir(root)
                try:
                    from config import load_config
                    from sandbox import DockerSandboxManager

                    config = load_config(str(root))["config"]
                    if not args.no_start:
                        manager = DockerSandboxManager(config)
                        ok, message = manager.start_sandbox(sandbox_id)
                        if not ok:
                            raise RuntimeError(f"restored sandbox did not start: {message}")
                finally:
                    os.chdir(previous_cwd)
                    sys.path.pop(0)
            except Exception:
                if not args.no_start:
                    subprocess.run(
                        ["docker", "rm", "-f", f"sndbx-{sandbox_id}"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                if registration_backup is not None and registration_backup.exists():
                    (root / "config.json5").write_text(
                        registration_backup.read_text(encoding="utf-8"), encoding="utf-8"
                    )
                    registration_backup.unlink(missing_ok=True)
                if image_target.exists():
                    shutil.rmtree(image_target)
                for destination in reversed(moved_external):
                    if destination.exists():
                        shutil.rmtree(destination)
                raise

    if not args.keep_registration_backup and registration_backup.exists():
        registration_backup.unlink()
    print(f"Restored {sandbox_id} into {image_target}")


def main() -> int:
    """Parse arguments and return an operator-visible status."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", help="sndbx portable .tar.gz archive")
    parser.add_argument("--root", required=True, help="clean sndbx checkout")
    parser.add_argument(
        "--no-start",
        action="store_true",
        help="validate and register without starting the restored VM",
    )
    parser.add_argument(
        "--keep-registration-backup",
        action="store_true",
        help="retain config.json5.pre-portable-restore.bak",
    )
    args = parser.parse_args()
    try:
        restore(args)
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError, tarfile.TarError) as error:
        print(f"Restore failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
