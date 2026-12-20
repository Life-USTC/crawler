"""Locate crawler-managed blobs after changing the archive root or working directory."""

import re
from pathlib import Path


def blob_key(path: Path) -> Path | None:
    """Recognize only the content-addressed suffixes written by Store and the outbox."""
    digest = path.stem
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    if path.parent.name == "pages" and path.suffix == ".html":
        return Path("pages", path.name)
    if path.parent.name != digest[:2]:
        return None
    group = path.parent.parent.name
    if group in {"assets", "media"}:
        return Path(group, digest[:2], path.name)
    if group == "sha256" and path.parent.parent.parent.name == "sync-objects" and not path.suffix:
        return Path("sync-objects", "sha256", digest[:2], digest)
    return None


def archive_path(data_dir: Path, value: str) -> Path:
    """Rebase generated paths, preserving explicit paths for other local inputs."""
    path = Path(value)
    key = blob_key(path)
    if key is not None:
        return data_dir / key
    if path.parts and path.parts[0] == data_dir.name:
        path = Path(*path.parts[1:])
    return data_dir / path


def archive_file(data_dir: Path, value: str | None, group: str) -> Path | None:
    """Allow only regular files resolved inside the selected archive's group."""
    if not value:
        return None
    path = archive_path(data_dir, value)
    try:
        resolved = path.resolve()
        root = data_dir.resolve()
        key = blob_key(path)
        if key is not None and resolved != root / key:
            return None
        if resolved.is_relative_to(root / group) and resolved.is_file():
            return resolved
    except (OSError, ValueError):
        return None
    return None
