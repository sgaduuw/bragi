"""Keep a site's stored files and the rows that use them in step.

A crash or an error may leave a file that nothing uses, never a row
without its file. Hence: store under `lock_site_files`, in the transaction
that adds the row, and remove with `remove_unused_files` after the commit.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from sqlalchemy import or_, select, text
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
        for key in keys:
            if not storage_key_in_use(db, site_id, key):
                storage.resolve().remove(folder, key)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Unused files may be left in %r: %s", folder, sorted(keys))


def storage_key_in_use(db: Session, site_id: int, key: str) -> bool:
    """True when media, a smaller version or a dataset of this site uses `key`.

    Other sites don't count: each site has its own copy, in its own folder.
    """
    media = select(Attachment.id).where(Attachment.site_id == site_id)
    uses_key = AttachmentRendition.storage_key == key
    if key.count("/") == 2:
        # A queued version: the worker writes the file before it sets the key.
        original, width, format_slug = key.split("/")
        uses_key = or_(
            uses_key,
            (Attachment.storage_key == original)
            & (AttachmentRendition.size_label == f"{width}w")
            & (AttachmentRendition.format == format_slug),
        )
    return any(
        db.scalar(query.limit(1)) is not None
        for query in (
            media.where(Attachment.storage_key == key),
            media.join(AttachmentRendition).where(uses_key),
            select(Dataset.id).where(Dataset.site_id == site_id, Dataset.storage_key == key),
        )
    )
