"""Keep a site's stored files and the rows that use them in step.

An error or a killed process may leave a file that nothing uses, never a
row without its file. (A power cut can still undo the last commit.) Hence:
store under `lock_site_files`, in the transaction that adds the row, and
remove with `remove_unused_files` after the commit.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from bragi.core import storage
from bragi.core.models.attachment import Attachment
from bragi.core.models.attachment_rendition import AttachmentRendition
from bragi.core.models.dataset import Dataset

logger = logging.getLogger(__name__)


def lock_site_files(db: Session, site_id: int) -> None:
    """Keep others from removing or adding this site's files until the commit.

    Call before storing a file: `store` reuses one that is already there, and
    a delete could remove it before the new row is visible. The update changes
    nothing. Unlike `lock_editor_write` it works within a transaction.
    """
    db.execute(text("UPDATE sites SET id = id WHERE id = :id"), {"id": site_id})


def remove_unused_files(db: Session, site_id: int, folder: str, keys: Iterable[str]) -> None:
    """Remove the files behind `keys` that this site no longer uses.

    Call after the commit that dropped the rows. Checks again under the lock,
    because the same file may have been uploaded since. The change itself is
    already saved, so a failure is logged and leaves files behind.
    """
    keys = set(keys)
    try:
        lock_site_files(db, site_id)
        for key in keys - storage_keys_in_use(db, site_id):
            storage.resolve().remove(folder, key)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception(
            "Unused files may be left in %r (%d): %.500s", folder, len(keys), sorted(keys)
        )


def storage_keys_in_use(db: Session, site_id: int) -> set[str]:
    """The keys that media, smaller versions and datasets of this site use.

    Other sites don't count: each site has its own copy, in its own folder.
    One read for all keys, as a theme switch can drop thousands.
    """
    keys = set(db.scalars(select(Dataset.storage_key).where(Dataset.site_id == site_id)))
    keys.update(db.scalars(select(Attachment.storage_key).where(Attachment.site_id == site_id)))
    versions = select(
        Attachment.storage_key,
        AttachmentRendition.size_label,
        AttachmentRendition.format,
        AttachmentRendition.storage_key,
    ).join(AttachmentRendition, AttachmentRendition.attachment_id == Attachment.id)
    for original, size_label, format_slug, key in db.execute(
        versions.where(Attachment.site_id == site_id)
    ):
        keys.add(key or rendition_key(original, size_label, format_slug))
    return keys


def rendition_key(original: str, size_label: str, format_slug: str) -> str:
    """The key of a smaller version, also while its row is queued without one.

    The worker will write this file, and an earlier one may still be there.
    """
    return f"{original}/{size_label.removesuffix('w')}/{format_slug}"
