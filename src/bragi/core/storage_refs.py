"""Whether a site still uses a stored file."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from bragi.core.models.attachment import Attachment
from bragi.core.models.attachment_rendition import AttachmentRendition
from bragi.core.models.dataset import Dataset


def storage_key_in_use(db: Session, site_id: int, key: str) -> bool:
    """True when media, a smaller version or a dataset of this site uses `key`.

    Other sites don't count: each site has its own copy, in its own folder.
    Flush first, so the row being deleted or replaced isn't counted. That also
    takes the write lock, which keeps new references out until the commit.
    """
    media = select(Attachment.id).where(Attachment.site_id == site_id)
    return any(
        db.scalar(query.limit(1)) is not None
        for query in (
            media.where(Attachment.storage_key == key),
            media.join(AttachmentRendition).where(AttachmentRendition.storage_key == key),
            select(Dataset.id).where(Dataset.site_id == site_id, Dataset.storage_key == key),
        )
    )
