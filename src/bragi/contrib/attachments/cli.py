"""CLI commands for `bragi.contrib.attachments`.

`bragi media reindex` walks the image Attachment rows and fills in
any rendition slots missing from the current
`Settings.attachment_rendition_widths` ladder. Use this after
changing the ladder, or after an operator imports content from a
source that didn't carry renditions.
"""

from __future__ import annotations

import io
import sys
from dataclasses import replace
from datetime import timedelta
from typing import Any

import click
from flask import current_app
from flask.cli import with_appcontext
from PIL import Image
from sqlalchemy import and_ as sa_and
from sqlalchemy import delete as sa_delete
from sqlalchemy import or_ as sa_or
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from bragi.api import ImageMetadata
from bragi.core.db import SessionLocal
from bragi.core.image_metadata import strip_metadata
from bragi.core.image_processor import resize_and_encode
from bragi.core.media_usage import media_usage
from bragi.core.models.attachment import Attachment
from bragi.core.models.attachment_rendition import AttachmentRendition
from bragi.core.models.site import Site
from bragi.core.storage import read_bytes as storage_read_bytes
from bragi.core.storage import resolve as resolve_storage
from bragi.core.storage import site_files, store_rendition, write_atomic
from bragi.core.storage_refs import (
    lock_site_files,
    remove_unused_files,
    storage_keys_in_use,
)
from bragi.core.themes import rendition_target_content_type, resolved_widths
from bragi.core.time import naive_utcnow
from bragi.settings import settings


@click.group("media", help="Media library maintenance commands.")
def media_group() -> None:
    """Media library management commands."""


@media_group.command("reindex")
@click.option("--site", "site_slug", default=None, help="Limit to one site slug.")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Report what would change without writing rows or files.",
)
@with_appcontext
def reindex(site_slug: str | None, dry_run: bool) -> None:
    """Regenerate missing rendition slots for image attachments.

    Walks all image attachments (rows with a non-NULL width),
    compares their existing renditions against the configured
    ladder, and generates any missing slot below the source width.
    Existing rows are left alone; this is purely additive.
    """
    ladder = settings.attachment_rendition_widths
    backend = resolve_storage(current_app)
    registry = current_app.extensions.get("registry")
    if registry is None:
        click.echo("No registry on app; cannot resolve image processor.", err=True)
        sys.exit(1)

    counts = {
        "scanned": 0,
        "added": 0,
        "skipped_existing": 0,
        "skipped_no_processor": 0,
        "skipped_decode_failed": 0,
        "skipped_storage_read_failed": 0,
    }

    with SessionLocal() as db:
        query = select(Attachment).where(Attachment.width.is_not(None))
        site_filter_id: int | None = None
        if site_slug is not None:
            site_row = db.execute(select(Site).where(Site.slug == site_slug)).scalar_one_or_none()
            if site_row is None:
                click.echo(f"No site with slug {site_slug!r}.", err=True)
                sys.exit(1)
            site_filter_id = site_row.id
            query = query.where(Attachment.site_id == site_row.id)

        # Pre-load site slugs for the backend.read calls below.
        sites_by_id = {
            s.id: s
            for s in db.execute(
                select(Site)
                if site_filter_id is None
                else select(Site).where(Site.id == site_filter_id)
            ).scalars()
        }

        for att_id in db.scalars(query.with_only_columns(Attachment.id)).all():
            att = db.get(Attachment, att_id)
            if att is None:
                continue  # deleted in the admin since the listing
            counts["scanned"] += 1
            site = sites_by_id.get(att.site_id)
            if site is None:
                continue  # orphaned attachment, skip silently

            processor = registry.image_processor_for(att.content_type)
            if processor is None or processor.resize is None:
                counts["skipped_no_processor"] += 1
                continue

            existing_labels = {
                r.size_label
                for r in db.execute(
                    select(AttachmentRendition).where(AttachmentRendition.attachment_id == att.id)
                ).scalars()
            }
            missing = [w for w in ladder if w < (att.width or 0) and f"{w}w" not in existing_labels]
            if not missing:
                continue

            # Defer reading bytes until we know we'll write at least
            # one rendition. Dry run reports the plan without touching
            # storage, so a missing source file isn't fatal during
            # planning.
            data: bytes | None = None
            made: list[tuple[int, bytes, ImageMetadata]] = []
            for target_width in missing:
                if dry_run:
                    click.echo(f"would add: {site.slug}/{att.filename} -> {target_width}w")
                    counts["added"] += 1
                    continue
                if data is None:
                    try:
                        data = backend.read(site.upload_folder, att.storage_key)
                    except FileNotFoundError:
                        counts["skipped_storage_read_failed"] += 1
                        break
                resized = processor.resize(data, target_width)
                if resized is None:
                    counts["skipped_decode_failed"] += 1
                    continue
                resized_meta = processor.probe(resized)
                if resized_meta is None:
                    counts["skipped_decode_failed"] += 1
                    continue
                made.append((target_width, resized, resized_meta))

            # Lock only now: resizing is slow.
            if made:
                lock_site_files(db, site.id)
                # Compare the file too: SQLite reuses the id of a deleted image.
                key = db.scalar(
                    select(Attachment.storage_key).where(
                        Attachment.id == att_id, Attachment.site_id == site.id
                    )
                )
                if key != att.storage_key:
                    db.rollback()
                    continue
                queued = set(
                    db.scalars(
                        select(AttachmentRendition.size_label).where(
                            AttachmentRendition.attachment_id == att_id
                        )
                    )
                )
                made = [item for item in made if f"{item[0]}w" not in queued]
            for target_width, resized, resized_meta in made:
                resized_key, resized_size = backend.store(site.upload_folder, resized)
                db.add(
                    AttachmentRendition(
                        attachment_id=att_id,
                        size_label=f"{target_width}w",
                        # Backfill CLI still produces a single
                        # format per row; the worker-driven
                        # multi-format path lands in a later task.
                        format="original",
                        storage_key=resized_key,
                        content_type=att.content_type,
                        width=resized_meta.width,
                        height=resized_meta.height,
                        bytes_size=resized_size,
                        status="done",
                    )
                )
                counts["added"] += 1
            db.commit()

            counts["skipped_existing"] += len(existing_labels)

    label = "Dry run" if dry_run else "Reindex"
    click.echo(f"{label} complete:")
    for k, v in counts.items():
        click.echo(f"  {k}: {v}")


@media_group.command("process-renditions")
@click.option(
    "--limit",
    type=int,
    default=None,
    help="Maximum rows to claim per pass (default: Settings.attachment_rendition_worker_batch).",
)
@with_appcontext
def process_renditions(limit: int | None) -> None:
    """Drain pending attachment rendition rows.

    Claims up to `--limit` rows in one UPDATE: any `pending` row,
    plus any `processing` row whose `claimed_at` is older than
    `Settings.attachment_rendition_reclaim_after_seconds` (a
    previous worker crashed mid-batch; the row's status never
    advanced and would otherwise sit forever). Reads the parent
    attachment's original bytes, calls `resize_and_encode(...)`
    per row's `(width, format)`, writes the file via
    `store_rendition(...)`, then marks the row `done`. Encoder /
    IO failures bump `attempts` and re-pend until
    `Settings.attachment_rendition_max_attempts` (default 3),
    after which the row is `failed`. Each row is saved on its own,
    and only while this run still holds its claim: a row that was
    deleted or reclaimed meanwhile is skipped.
    """
    batch = limit if limit is not None else settings.attachment_rendition_worker_batch
    max_attempts = settings.attachment_rendition_max_attempts
    now = naive_utcnow()
    reclaim_cutoff = now - timedelta(seconds=settings.attachment_rendition_reclaim_after_seconds)

    with SessionLocal() as db:
        # Two-step claim: select ids, then UPDATE them to
        # `processing` (stamping `claimed_at` so the next tick can
        # tell if THIS run later orphans them too) in one statement
        # so a parallel worker can't pick them up. SQLite has no
        # SKIP LOCKED so the gap between SELECT and UPDATE is the
        # small window the dev scheduler's single-worker assumption
        # rests on; production can run multiple workers if the
        # conditional UPDATE is honest about its WHERE.
        pending_ids = list(
            db.execute(
                select(AttachmentRendition.id)
                .where(
                    sa_or(
                        AttachmentRendition.status == "pending",
                        sa_and(
                            AttachmentRendition.status == "processing",
                            AttachmentRendition.claimed_at < reclaim_cutoff,
                        ),
                    )
                )
                .order_by(AttachmentRendition.id)
                .limit(batch)
            ).scalars()
        )
        if not pending_ids:
            click.echo("no pending renditions")
            return
        db.execute(
            update(AttachmentRendition)
            .where(
                AttachmentRendition.id.in_(pending_ids),
                sa_or(
                    AttachmentRendition.status == "pending",
                    sa_and(
                        AttachmentRendition.status == "processing",
                        AttachmentRendition.claimed_at < reclaim_cutoff,
                    ),
                ),
            )
            .values(status="processing", claimed_at=now)
        )
        db.commit()

        done_count = 0
        failed_count = 0
        for rendition_id in pending_ids:
            # Encoding is slow and holds no lock, so the row can go meanwhile.
            # The id alone doesn't tell: SQLite reuses the id of a deleted row.
            # A row with another claim, or none, is not ours to change.
            claimed = (
                AttachmentRendition.id == rendition_id,
                AttachmentRendition.status == "processing",
                AttachmentRendition.claimed_at == now,
            )
            job = db.execute(
                select(
                    AttachmentRendition.size_label,
                    AttachmentRendition.format,
                    AttachmentRendition.attempts,
                    Attachment.storage_key,
                    Attachment.content_type,
                    Site.id.label("site_id"),
                    Site.upload_folder,
                )
                .join(Attachment, AttachmentRendition.attachment_id == Attachment.id)
                .join(Site, Attachment.site_id == Site.id)
                .where(*claimed)
            ).one_or_none()
            if job is None:
                continue
            try:
                original = storage_read_bytes(job.upload_folder, job.storage_key)
                width = int(job.size_label.rstrip("w"))
                rendition_bytes = resize_and_encode(
                    original,
                    target_width=width,
                    target_format=job.format,
                    source_content_type=job.content_type,
                )
                if rendition_bytes is None:
                    raise RuntimeError(f"encoder returned None for {width}w / {job.format}")
                with Image.open(io.BytesIO(rendition_bytes)) as img:
                    actual_width, actual_height = img.width, img.height
                lock_site_files(db, job.site_id)
                saved = db.scalar(
                    update(AttachmentRendition)
                    .where(*claimed)
                    .values(
                        storage_key=f"{job.storage_key}/{width}/{job.format}",
                        width=actual_width,
                        height=actual_height,
                        bytes_size=len(rendition_bytes),
                        status="done",
                        processed_at=naive_utcnow(),
                        claimed_at=None,
                    )
                    .returning(AttachmentRendition.id)
                )
                if saved is not None:
                    store_rendition(
                        job.upload_folder,
                        job.storage_key,
                        width=width,
                        format_slug=job.format,
                        data=rendition_bytes,
                    )
                db.commit()
                if saved is not None:
                    done_count += 1
            except OperationalError as exc:
                # A busy database says nothing about the image: use no attempt
                # and keep the claim, so that a later run reclaims the row.
                db.rollback()
                click.echo(f"rendition {rendition_id} left for a later run: {exc.orig}", err=True)
            except Exception as exc:  # noqa: BLE001 -- worker resilience
                db.rollback()
                attempts = job.attempts + 1
                saved = db.scalar(
                    update(AttachmentRendition)
                    .where(*claimed)
                    .values(
                        attempts=attempts,
                        last_error=str(exc),
                        status="failed" if attempts >= max_attempts else "pending",
                        claimed_at=None,
                    )
                    .returning(AttachmentRendition.id)
                )
                db.commit()
                if saved is not None:
                    failed_count += 1

    click.echo(f"processed {done_count} rendition(s); {failed_count} failed/re-pended")


def _remake_renditions(db: Session, site: Site, app: Any) -> int:
    """Drop every rendition of `site` and queue the ones its theme wants.

    Shared between the `bragi media regenerate-all` CLI and the admin
    POST endpoint. Commits, and removes the files of sizes that are no
    longer made. The others stay until the worker replaces them. Returns
    the number queued.
    """
    _measure_images(db, site, app)
    keys = storage_keys_in_use(db, site.id)
    db.execute(
        sa_delete(AttachmentRendition).where(
            AttachmentRendition.attachment_id.in_(
                select(Attachment.id).where(Attachment.site_id == site.id)
            )
        )
    )
    added = _enqueue_missing_renditions(db, site, app)
    db.commit()
    remove_unused_files(db, site.id, site.upload_folder, keys)
    return added


def _measure_images(db: Session, site: Site, app: Any) -> None:
    """Fill in the size of images that have none, as some importers stored them.

    Commits after each one: that keeps the database unlocked while it reads
    files, and a request that takes too long can be continued.
    """
    registry = app.extensions["registry"]
    folder = site.upload_folder
    images = db.execute(
        select(Attachment.id, Attachment.storage_key, Attachment.content_type).where(
            Attachment.site_id == site.id, Attachment.width.is_(None)
        )
    ).all()
    for id_, key, content_type in images:
        processor = registry.image_processor_for(content_type)
        if processor is None:
            continue
        try:
            meta = processor.probe(storage_read_bytes(folder, key))
        except OSError:
            continue  # the file is gone
        if meta is not None:
            # Compare the file too: SQLite reuses the id of a deleted image.
            db.execute(
                update(Attachment)
                .where(Attachment.id == id_, Attachment.storage_key == key)
                .values(width=meta.width, height=meta.height)
            )
            db.commit()


def _enqueue_missing_renditions(db: Session, site: Site, app: Any) -> int:
    """Enqueue pending renditions for any gaps under the active theme.

    Shared between the `bragi media regenerate-missing` CLI and the
    admin POST endpoint so both call sites enqueue identically.
    The caller owns the transaction commit; this helper only
    `db.add()`s the new rows.

    Why a separate helper instead of `ctx.invoke()` from the view:
    a Flask view doesn't have a click context, and synthesising one
    just to share a few lines of gap-detection logic would be
    higher friction than a plain function call. Returns the count
    of pending rows added so the caller can flash / echo it.
    """
    registry = app.extensions.get("registry")
    theme = registry.theme(site.theme) if registry and site.theme else None
    widths = resolved_widths(theme)
    formats = ("avif", "webp", "original")
    target = {(f"{w}w", f) for w in widths for f in formats}

    attachments = (
        db.execute(select(Attachment).where(Attachment.site_id == site.id)).scalars().all()
    )
    added = 0
    for attachment in attachments:
        if attachment.width is None:
            continue
        existing = {
            (r.size_label, r.format)
            for r in db.execute(
                select(AttachmentRendition).where(
                    AttachmentRendition.attachment_id == attachment.id
                )
            ).scalars()
        }
        for size_label, fmt in target - existing:
            # Don't enqueue widths larger than the source: the
            # encoder's no-upscale check would skip them anyway,
            # but we'd churn the worker and accumulate `failed`
            # rows on every regenerate-missing call.
            width_px = int(size_label.rstrip("w"))
            if width_px >= attachment.width:
                continue
            db.add(
                AttachmentRendition(
                    attachment_id=attachment.id,
                    size_label=size_label,
                    format=fmt,
                    content_type=rendition_target_content_type(fmt, attachment.content_type),
                    status="pending",
                )
            )
            added += 1
    return added


@media_group.command("regenerate-missing")
@click.option("--site", "site_slug", required=True, help="Site slug to scan.")
@with_appcontext
def regenerate_missing(site_slug: str) -> None:
    """Enqueue pending renditions for every gap.

    Scans `site_slug`'s image attachments; for each, computes the
    `(width, format)` set the active theme wants (via
    `resolved_widths(active_theme)` × `{avif, webp, original}`)
    and inserts a `status='pending'` row for any combination not
    already present. The worker
    (`bragi media process-renditions`) drains them later.

    Images without a recorded size are measured first; other files
    are skipped.
    """
    with SessionLocal() as db:
        site = db.execute(select(Site).where(Site.slug == site_slug)).scalar_one_or_none()
        if site is None:
            click.echo(f"No site with slug {site_slug!r}.", err=True)
            raise click.exceptions.Exit(1)
        _measure_images(db, site, current_app)
        added = _enqueue_missing_renditions(db, site, current_app)
        db.commit()
    click.echo(f"Enqueued {added} pending rendition(s) for site {site_slug!r}.")


@media_group.command("regenerate-all")
@click.option("--site", "site_slug", required=True, help="Site slug to scan.")
@click.option(
    "--yes",
    is_flag=True,
    help="Required confirmation for the destructive op.",
)
@with_appcontext
def regenerate_all(site_slug: str, yes: bool) -> None:
    """Drop every rendition row for a site, then re-enqueue from
    scratch under the active theme.

    Use after a backwards-incompatible change to the rendition
    layout, or to clear out stale `failed` rows after fixing the
    underlying cause.
    """
    if not yes:
        raise click.UsageError("regenerate-all is destructive; pass --yes to confirm.")

    with SessionLocal() as db:
        site = db.execute(select(Site).where(Site.slug == site_slug)).scalar_one_or_none()
        if site is None:
            click.echo(f"No site with slug {site_slug!r}.", err=True)
            raise click.exceptions.Exit(1)
        added = _remake_renditions(db, site, current_app)
    click.echo(f"Enqueued {added} pending rendition(s) for site {site_slug!r}.")


@media_group.command("strip-metadata")
@click.option("--site", "site_slug", default=None, help="Limit to one site slug.")
@click.option("--dry-run", is_flag=True, help="Report what would change without writing.")
@with_appcontext
def strip_stored_metadata(site_slug: str | None, dry_run: bool) -> None:
    """Remove location and other metadata from images already stored.

    New uploads are cleaned on arrival; this is for images from before
    that, and for a restored older backup. Files keep their address, so
    content needs no changes. Safe to run again.
    """
    if resolve_storage(current_app).name != "local":
        raise click.ClickException("Only the local storage backend is supported.")
    cleaned = 0
    unreadable = 0
    with SessionLocal() as db:
        query = select(Site).order_by(Site.slug)
        if site_slug is not None:
            query = query.where(Site.slug == site_slug)
        sites = list(db.scalars(query))
        if site_slug is not None and not sites:
            raise click.ClickException(f"No site with slug {site_slug!r}.")
        for site in sites:
            for key, path in site_files(site.upload_folder):
                try:
                    data = path.read_bytes()
                    clean = strip_metadata(data)
                except FileNotFoundError:
                    continue  # deleted in the admin since the listing
                except ValueError as exc:
                    unreadable += 1
                    click.echo(f"not cleaned: {path}: {exc}", err=True)
                    continue
                dirty = clean != data
                if not dry_run:
                    lock_site_files(db, site.id)
                    if not path.exists():
                        db.rollback()  # deleted while it was being cleaned
                        continue
                if dirty:
                    cleaned += 1
                    click.echo(f"{'would clean' if dry_run else 'cleaned'}: {path}")
                if dry_run:
                    continue
                attachment = db.scalar(
                    select(Attachment).where(
                        Attachment.site_id == site.id, Attachment.storage_key == key
                    )
                )
                renditions = db.scalars(
                    select(AttachmentRendition)
                    .join(Attachment, AttachmentRendition.attachment_id == Attachment.id)
                    .where(Attachment.site_id == site.id, AttachmentRendition.storage_key == key)
                ).all()
                if dirty:
                    if attachment is not None or renditions:
                        click.echo(f"  purge from your CDN: {site.base_url}/attachments/{key}")
                    write_atomic(path, clean)
                # Also for clean files: an earlier run may have stopped here.
                if attachment is not None:
                    attachment.size_bytes = len(clean)
                for rendition in renditions:
                    rendition.bytes_size = len(clean)
                db.commit()
    click.echo(
        f"{cleaned} file(s) {'to clean' if dry_run else 'cleaned'}; {unreadable} unreadable."
    )
    if unreadable:
        raise click.exceptions.Exit(1)


@media_group.command("check")
@click.option("--site", "site_slug", required=True, help="Site slug to scan.")
@with_appcontext
def check_media(site_slug: str) -> None:
    """Report missing local media referenced by content and saved snapshots."""
    backend = resolve_storage(current_app)
    missing = 0
    with SessionLocal() as db:
        site = db.scalar(select(Site).where(Site.slug == site_slug))
        if site is None:
            raise click.ClickException(f"No site with slug {site_slug!r}.")
        attachments = list(db.scalars(select(Attachment).where(Attachment.site_id == site.id)))
        ids = {a.id for a in attachments}
        keys = {a.storage_key for a in attachments}
        renditions = list(
            db.scalars(
                select(AttachmentRendition).where(AttachmentRendition.attachment_id.in_(ids))
            )
        )
        keys.update(r.storage_key for r in renditions if r.storage_key)
        originals = {a.id: a.storage_key for a in attachments}
        completed: dict[str, set[str]] = {}
        for rendition in renditions:
            if rendition.status == "done" and rendition.storage_key:
                completed.setdefault(originals[rendition.attachment_id], set()).add(
                    rendition.storage_key
                )
        refs = media_usage(db, site)
        # Social cards and responsive images select completed renditions at render
        # time, so their URLs need not appear in the stored Markdown.
        for ref in tuple(refs):
            for key in sorted(completed.get(ref.storage_key or "", set())):
                refs.append(replace(ref, storage_key=key))
        refs = list(dict.fromkeys(refs))
        for ref in refs:
            reason = None
            if ref.storage_key not in keys or (
                ref.attachment_id is not None and ref.attachment_id not in ids
            ):
                reason = "missing record"
            else:
                try:
                    backend.read(site.upload_folder, ref.storage_key)
                except FileNotFoundError:
                    reason = "missing bytes"
            if reason:
                missing += 1
                target = (
                    f"/attachments/{ref.storage_key}"
                    if ref.storage_key
                    else f"attachment #{ref.attachment_id}"
                )
                click.echo(
                    f"{ref.source_type} #{ref.source_id} {ref.title!r} [{ref.status}] "
                    f"{ref.field}: {target}: {reason}"
                )
    click.echo(f"Checked {len(refs)} known references; {missing} missing.")
    click.echo(
        "Scope: local content, working copies, revisions, featured images "
        "and completed renditions. "
        "External sites, plugin fields, structured resume data, custom themes/settings and "
        "browser-only drafts are not checked; "
        "literal URLs in code examples are included."
    )
    if missing:
        raise click.exceptions.Exit(1)
