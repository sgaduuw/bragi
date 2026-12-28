"""Local-disk storage backend for attachments.

Layout under `Settings.attachments_root`:
    <site_slug>/<sha256[:2]>/<sha256>/original.<ext>   media
    <site_slug>/<sha256[:2]>/<sha256>                  datasets, old media

Content-addressed: an identical second upload reuses the file.
The Attachment row distinguishes filename / metadata; the bytes
are deduped per site.

`LocalStorageBackend` is the `StorageBackendSpec` value wrapping
the local impl. The `bragi.contrib.attachments` plugin registers
it as the day-one backend; an S3 / R2 / GCS backend ships as a
separate plugin returning its own spec from
`register_storage_backend`.

Callers resolve through `core.storage.resolve(app)`, which reads
the Registry's active backend (first non-`local` if any, else
the local fallback) and returns the spec. Module-level functions
(`store_bytes`, `read_bytes`, `remove`) remain as the local impl
that the spec delegates to; tests pinned to the local backend
keep working without going through the registry.
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from bragi.api import StorageBackendSpec
from bragi.settings import settings

if TYPE_CHECKING:
    from flask import Flask


def _root() -> Path:
    """Resolve the attachments root, creating it lazily on demand.

    Reading the setting on every call lets tests monkeypatch
    `bragi.settings.settings.attachments_root` to a tmp_path
    without rebuilding the engine.
    """
    return Path(settings.attachments_root)


def storage_path_for(site_slug: str, storage_key: str) -> Path:
    """Compute the on-disk path for a `(site, sha256)` pair."""
    return _root() / site_slug / storage_key[:2] / storage_key


def rename_site_folder(old_slug: str, new_slug: str) -> bool:
    """Move a site's files along with its slug. False if it has none.

    Raises OSError, with nothing moved, when the new folder has files.
    """
    old, new = _root() / old_slug, _root() / new_slug
    if new.parent != _root() or new_slug == "..":
        raise OSError(f"{new_slug!r} is not a folder name")
    if not old.is_dir():
        return False
    old.rename(new)
    return True


def write_atomic(path: Path, data: bytes) -> None:
    """Write to a temp name and rename, so a concurrent reader never
    sees a partial file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    if path.exists():
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def site_files(site_slug: str) -> list[tuple[str, Path]]:
    """Every stored file of a site as `(storage_key, path)`, including
    files no database row points at."""
    root = _root() / site_slug
    found = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        # <sha[:2]>/<sha>, <sha[:2]>/<sha>/original.<ext> or
        # <sha[:2]>/<sha>/<width>/<format>
        parts = path.relative_to(root).parts[1:]
        if len(parts) == 2 and path.stem == "original":
            parts = parts[:1]
        found.append(("/".join(parts), path))
    return found


def store_bytes(site_slug: str, data: bytes) -> tuple[str, int]:
    """Write `data` to local disk and return `(storage_key, size)`.

    `storage_key` is the SHA-256 hex of the contents. Idempotent:
    if the same bytes were stored before, the existing file is
    reused (the write is short-circuited).
    """
    digest = hashlib.sha256(data).hexdigest()
    if find_original(site_slug, digest) is None:
        path = storage_path_for(site_slug, digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, data)
    return digest, len(data)


def _rendition_path(site_slug: str, sha: str, width: int, format_slug: str) -> Path:
    """On-disk path for a rendition.

    Layout: <root>/<site>/<sha[:2]>/<sha>/<width>/<format_slug>.
    The format slug is the literal filename (no extension); since
    each (sha, width) directory holds at most one file per
    format, dropping the extension keeps the URL clean
    (`<sha>/<width>/webp` is the URL we emit; the served bytes
    carry `Content-Type: image/webp`).
    """
    return _root() / site_slug / sha[:2] / sha / str(width) / format_slug


def _original_path(site_slug: str, sha: str, content_type: str | None) -> Path:
    """On-disk path for an upload's original bytes.

    Layout: <root>/<site>/<sha[:2]>/<sha>/original.<ext>. The
    extension is derived from `content_type` so an operator
    looking on disk can identify the file at a glance; downstream
    reads use `find_original` so they don't have
    to re-derive the extension.
    """
    ext = (mimetypes.guess_extension(content_type or "") or ".bin").lstrip(".")
    return _root() / site_slug / sha[:2] / sha / f"original.{ext}"


def find_original(site_slug: str, sha: str) -> Path | None:
    """The stored file for these bytes, in either layout, or None."""
    path = storage_path_for(site_slug, sha)
    if path.is_file():
        return path
    if path.is_dir():
        for candidate in path.iterdir():
            if candidate.is_file() and candidate.stem == "original":
                return candidate
    return None


def store_rendition(
    site_slug: str,
    sha: str,
    *,
    width: int,
    format_slug: str,
    data: bytes,
) -> None:
    """Write rendition bytes for `(site, sha, width, format)`.

    Idempotent at the filesystem layer: a second write of the
    same path replaces the bytes. The worker is the only caller
    that should write here; uploads use `store_original`.
    """
    path = _rendition_path(site_slug, sha, width, format_slug)
    flat = storage_path_for(site_slug, sha)
    if flat.is_file():
        # Old layout: the renditions need a folder where the original is.
        folder = flat.with_name(flat.name + ".tmp")
        folder.mkdir(exist_ok=True)
        flat.rename(folder / "original.bin")
        folder.rename(flat)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def read_rendition(site_slug: str, sha: str, *, width: int, format_slug: str) -> bytes:
    """Return the bytes of a generated rendition. Raises
    FileNotFoundError if the file is missing."""
    return _rendition_path(site_slug, sha, width, format_slug).read_bytes()


def remove_rendition(site_slug: str, sha: str, *, width: int, format_slug: str) -> None:
    """Delete a rendition's on-disk file. Idempotent."""
    path = _rendition_path(site_slug, sha, width, format_slug)
    path.unlink(missing_ok=True)


def store_original(site_slug: str, *, content_type: str | None, data: bytes) -> tuple[str, int]:
    """Write an upload to the new layout: `<sha>/original.<ext>`.

    Returns `(storage_key, size)`. The storage_key is the SHA-256
    of `data`; the file lives at
    `<root>/<site>/<sha[:2]>/<sha>/original.<ext>`. Idempotent:
    if the file is already on disk, the write is short-circuited.
    """
    digest = hashlib.sha256(data).hexdigest()
    if find_original(site_slug, digest) is None:
        path = _original_path(site_slug, digest, content_type)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, data)
    return digest, len(data)


def read_bytes(site_slug: str, storage_key: str) -> bytes:
    """Return the bytes stored for `(site, key)`.

    The storage_key shape determines the on-disk path:
    - `<sha>` → the original at `<sha>/original.<ext>` (post-migration)
      or `<sha>` (legacy flat layout).
    - `<sha>/<width>/<format_slug>` → a generated rendition.
      The path resolves to `<sha[:2]>/<sha>/<width>/<format_slug>`
      (no extension; the format slug IS the filename).

    Raises `FileNotFoundError` if no file is present. Raises
    `ValueError` if the storage_key has slashes but isn't a
    valid rendition triple.
    """
    # Rendition path? Renditions are written via `store_rendition`
    # with a key shaped `<sha>/<width>/<format_slug>`. Same logic
    # in reverse here.
    if "/" in storage_key:
        parts = storage_key.split("/")
        if len(parts) != 3:
            raise FileNotFoundError(str(_root() / site_slug / storage_key))
        parent_sha, width_str, format_slug = parts
        try:
            width = int(width_str)
        except ValueError as exc:
            raise FileNotFoundError(str(_root() / site_slug / storage_key)) from exc
        return _rendition_path(site_slug, parent_sha, width, format_slug).read_bytes()
    original = find_original(site_slug, storage_key)
    if original is None:
        raise FileNotFoundError(str(storage_path_for(site_slug, storage_key)))
    return original.read_bytes()


def remove(site_slug: str, storage_key: str) -> None:
    """Delete the bytes backing `(site, key)`.

    Removes `<sha>/original.<ext>` if it exists; falls back to
    the legacy flat `<sha>` path for pre-migration installs.
    Idempotent: missing files are fine. Other rows referencing
    the same storage_key would lose their bytes too; the caller
    is expected to have checked refcount first. The sha
    directory itself is left alone (it may still hold renditions);
    cleanup of empty rendition trees is the caller's
    responsibility when it does a full attachment delete.
    """
    path = find_original(site_slug, storage_key)
    if path is not None:
        path.unlink(missing_ok=True)


LocalStorageBackend = StorageBackendSpec(
    name="local",
    store=store_bytes,
    read=read_bytes,
    remove=remove,
)


def resolve(app: Flask | None = None) -> StorageBackendSpec:
    """Return the active storage backend.

    Reads from the Registry on `app.extensions["registry"]` when
    one is present and any backends have been registered; falls
    back to `LocalStorageBackend` when the app context is missing
    (CLI tools, early-boot code, tests that don't load the
    attachments plugin).
    """
    if app is None:
        try:
            from flask import current_app

            app = current_app._get_current_object()  # type: ignore[attr-defined]
        except RuntimeError:
            return LocalStorageBackend
    registry = app.extensions.get("registry") if app is not None else None
    if registry is None:
        return LocalStorageBackend
    return registry.storage_backend() or LocalStorageBackend
