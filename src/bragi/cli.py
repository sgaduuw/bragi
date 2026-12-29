"""Top-level CLI group exposed as the `bragi` console script.

Plugins extend this group via the `register_cli_command` hook.
Core maintenance commands (session purge, db vacuum, backup,
export, and migrations) live here directly because they operate on
core infrastructure, not plugin-owned data.

Invoke as `bragi <subcommand>` (the console script registered in
pyproject.toml's [project.scripts]). The legacy
`flask --app bragi.apps.admin:create_admin_app <subcommand>` form
still works via FlaskGroup's app-factory discovery.
"""

from __future__ import annotations

import os
import sys
import tarfile
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

import click
from flask import Flask
from flask.cli import FlaskGroup, with_appcontext
from sqlalchemy import select, text

from bragi.core.db import SessionLocal, engine
from bragi.core.export import ExportResult, export_site
from bragi.core.middleware.sessions import purge_expired_sessions
from bragi.core.models.site import Site
from bragi.core.time import aware_utcnow
from bragi.settings import settings

if TYPE_CHECKING:
    from flask.cli import ScriptInfo


def _create_app_for_cli(info: ScriptInfo | None = None) -> Flask:
    """Factory hook for the standalone `bragi` Click group.

    FlaskGroup passes a ScriptInfo instance, which we ignore (no
    per-invocation config), and we return the same app
    `create_admin_app()` builds. Import is local to dodge a
    top-of-module circular: bragi.cli is imported by the admin
    app's factory via register_cli_command during create_admin_app.
    """
    from bragi.apps.admin import create_admin_app

    return create_admin_app()


@click.group(cls=FlaskGroup, create_app=_create_app_for_cli)
def bragi() -> None:
    """bragi CLI. Every command registered via register_cli_command
    is available as `bragi <command>`. Same backing as
    `flask --app bragi.apps.admin:create_admin_app <command>`; both
    invocations stay supported."""


@bragi.group("plugins")
def plugins_group() -> None:
    """Plugin platform introspection (#190)."""


@plugins_group.command("list")
@with_appcontext
def plugins_list() -> None:
    """Print every registered plugin, its origin, and its hookimpl count.

    Reads the live plugin manager attached to the admin app
    (`app.extensions["plugin_manager"]`). Useful when triaging a
    plugin that isn't taking effect ("is it even registered?")
    and as a quick capability survey for third-party plugin
    authors.

    Columns:

    - plugin name (the `bragi.plugins` entry-point name)
    - distribution / origin: "in-tree" for plugins shipping
      under `bragi.contrib.*`, else the distribution name +
      version reported by `importlib.metadata`.
    - hookimpl count: number of hookspecs this plugin
      participates in.
    """
    from flask import current_app

    pm = current_app.extensions.get("plugin_manager")
    if pm is None:
        click.echo("no plugin_manager bound on current_app", err=True)
        sys.exit(2)

    # Build a per-plugin distribution lookup once. `list_plugin_distinfo`
    # only includes plugins discovered via entry points (the way bragi
    # loads them), so the lookup covers everything we expect.
    dist_by_plugin = {id(plugin): dist for plugin, dist in pm.list_plugin_distinfo()}

    rows: list[tuple[str, str, int]] = []
    for name, plugin in pm.list_name_plugin():
        hookimpls = pm.get_hookcallers(plugin) or []
        count = len(hookimpls)
        module_name = getattr(plugin, "__name__", "") or ""
        if module_name.startswith("bragi.contrib."):
            origin = "in-tree"
        else:
            dist = dist_by_plugin.get(id(plugin))
            if dist is not None:
                origin = f"{dist.project_name} {dist.version}"
            else:
                origin = module_name or "?"
        rows.append((name, origin, count))

    rows.sort(key=lambda r: r[0])
    name_w = max((len(r[0]) for r in rows), default=4)
    origin_w = max((len(r[1]) for r in rows), default=6)
    click.echo(f"{'plugin'.ljust(name_w)}  {'origin'.ljust(origin_w)}  hooks")
    click.echo(f"{'-' * name_w}  {'-' * origin_w}  -----")
    for name, origin, count in rows:
        click.echo(f"{name.ljust(name_w)}  {origin.ljust(origin_w)}  {count}")


@bragi.group("session")
def session_group() -> None:
    """Session storage management."""


@session_group.command("purge")
def purge_sessions() -> None:
    """Delete all expired session rows.

    Intended for periodic cron invocation. Output is the number of
    rows removed; exit code is always 0 (no-op when there's nothing
    to purge).
    """
    count = purge_expired_sessions()
    click.echo(f"Purged {count} expired session(s).")


@bragi.group("db")
def db_group() -> None:
    """SQLite maintenance commands.

    Invoked by the task-runner sidecar on a long cadence; safe to
    run ad-hoc.
    """


@db_group.command("analyze")
def db_analyze() -> None:
    """Refresh `sqlite_stat1` so the planner picks the right indexes.

    Should run daily; cheap on a CMS-sized DB. SQLite's ANALYZE is
    a no-op when nothing has changed enough to warrant new stats.
    """
    # AUTOCOMMIT so ANALYZE doesn't run inside an implicit
    # transaction. Cheap on bragi-sized data.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text("ANALYZE"))
    click.echo("db analyze: ok")


@db_group.command("upgrade")
@click.argument("revision", default="head")
def db_upgrade(revision: str) -> None:
    """Apply pending migrations up to REVISION (default: head).

    Wraps `alembic upgrade` and resolves the migration scripts from
    the bundled `bragi.alembic` package, so this works from any
    working directory regardless of where bragi-cms was pip-installed.

    REVISION is an alembic revision identifier or `head`. Examples:
    `bragi db upgrade` (same as `bragi db upgrade head`),
    `bragi db upgrade +1`, `bragi db upgrade abc123ef`.
    """
    from alembic import command as alembic_cmd
    from alembic.config import Config

    # `bragi:alembic` is the package-relative script_location;
    # alembic resolves it via importlib.resources so no cwd dependency.
    cfg = Config()
    cfg.set_main_option("script_location", "bragi:alembic")
    if db_url := settings.database_url:
        cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_cmd.upgrade(cfg, revision)
    click.echo(f"db upgrade to {revision!r}: ok")


@db_group.command("downgrade")
@click.argument("revision")
def db_downgrade(revision: str) -> None:
    """Revert migrations down to REVISION.

    REVISION must be an alembic revision identifier or `base`.
    Examples: `bragi db downgrade -1`, `bragi db downgrade base`.
    Destructive: confirm the migration is reversible before running.
    """
    from alembic import command as alembic_cmd
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", "bragi:alembic")
    if db_url := settings.database_url:
        cfg.set_main_option("sqlalchemy.url", db_url)
    alembic_cmd.downgrade(cfg, revision)
    click.echo(f"db downgrade to {revision!r}: ok")


@db_group.command("vacuum")
def db_vacuum() -> None:
    """Compact the DB file and truncate the WAL.

    Heavier than ANALYZE; weekly cadence is typical. VACUUM cannot
    run inside a transaction. SQLite-only: the `PRAGMA
    wal_checkpoint(TRUNCATE)` finaliser is SQLite-specific and
    would 500 on Postgres. Without the gate the scheduler sidecar
    would log `failed rc=*` lines on its weekly tick under a
    Postgres `BRAGI_DATABASE_URL` until ops notice; same shape
    as the `bragi backup` gate.
    """
    if engine.dialect.name != "sqlite":
        click.echo(
            f"bragi db vacuum requires SQLite; current engine is "
            f"`{engine.dialect.name}`. Use the engine's native "
            "maintenance command instead (e.g. `VACUUM (FULL)` "
            "for Postgres).",
            err=True,
        )
        sys.exit(2)
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text("VACUUM"))
        # PRAGMA wal_checkpoint(TRUNCATE) finalises the WAL collapse;
        # otherwise the WAL file can keep its old size on disk.
        conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
    click.echo("db vacuum: ok")


def _add_new_files(tar: tarfile.TarFile, added: dict[Path, bool]) -> None:
    """Add the attachments that aren't in `added`, and note them there, with
    True for a file. A missing folder adds nothing; an unreadable one raises."""

    def ignore_deleted(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):
            raise exc

    root = Path(settings.attachments_root).resolve()
    for folder, subfolders, names in os.walk(root, onerror=ignore_deleted):
        here = Path(folder)
        if added.get(here):
            # An old `<sha>` file, now uploaded again as a folder. We have the
            # same bytes, and an archive can't hold both. ponytail: a smaller
            # size made since is left out; "Remake all sizes" makes it again.
            subfolders.clear()
            continue
        for path in (here, *(here / name for name in sorted(subfolders + names))):
            if path in added or str(path) == tar.name:
                continue
            arcname = str(Path("attachments") / path.relative_to(root))
            is_file = path.is_file() and not path.is_symlink()
            with suppress(FileNotFoundError):  # deleted since the listing
                if is_file:
                    # Open it first: it may be replaced at any moment.
                    with path.open("rb") as file:
                        tar.addfile(tar.gettarinfo(arcname=arcname, fileobj=file), file)
                else:
                    tar.add(path, arcname, recursive=False)
                added[path] = is_file


@bragi.command("backup")
@click.option(
    "--output",
    "-o",
    "output_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Tarball output path. Defaults to `bragi-backup-YYYYMMDD-HHMMSS.tar.gz` in the CWD.",
)
def backup(output_path: Path | None) -> None:
    """Produce a one-file backup of the DB + attachments.

    Everything goes into a `.tar.gz` at `--output` (or a timestamped
    name in the CWD), in this order, so that the site can stay in use:

    1. The contents of `Settings.attachments_root`.
    2. The database. `VACUUM INTO <tempfile>` makes a consistent,
       restorable copy without WAL state.
    3. The files added since step 1. The database copy may mention
       them, just as it may not know yet that a file from step 1 was
       deleted. A file nothing mentions does no harm.

    Restore is documented as "extract the tarball, drop the DB +
    attachments into a fresh deployment, restart". There is no
    `restore` subcommand on purpose: a CLI that overwrites live
    state is a big risk for not much help.
    """
    if engine.dialect.name != "sqlite":
        # `VACUUM INTO` is SQLite-specific. An operator who pointed
        # `BRAGI_DATABASE_URL` at Postgres would otherwise hit an
        # opaque SQL error here instead of a usable message.
        click.echo(
            f"bragi backup requires SQLite; current engine is "
            f"`{engine.dialect.name}`. For Postgres use pg_dump; for "
            "other engines use the engine's native snapshot tool.",
            err=True,
        )
        sys.exit(2)
    if output_path is None:
        stamp = aware_utcnow().strftime("%Y%m%d-%H%M%S")
        output_path = Path.cwd() / f"bragi-backup-{stamp}.tar.gz"
    output_path = output_path.resolve()

    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / "bragi.db"
        # VACUUM INTO produces a consistent snapshot that includes
        # everything currently in the WAL; the result is a fully
        # restorable DB file with no companion -wal / -shm to
        # ship. AUTOCOMMIT because VACUUM (any form) refuses to
        # run inside a transaction. The destination path comes from
        # a freshly-created `tempfile.TemporaryDirectory()` so no
        # user-controlled bytes reach the SQL; we still SQL-escape
        # any single quote (POSIX permits `'` in path components,
        # however unusual on a host with a stock /tmp) by doubling
        # it, matching SQLite literal-string syntax.
        snapshot_lit = str(snapshot).replace("'", "''")
        # Under its own name only when complete.
        partial = output_path.with_name(output_path.name + ".partial")
        with tarfile.open(partial, "w:gz") as tar:
            added: dict[Path, bool] = {}
            _add_new_files(tar, added)
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                conn.execute(text(f"VACUUM INTO '{snapshot_lit}'"))
            tar.add(snapshot, arcname="bragi.db")
            _add_new_files(tar, added)
        partial.replace(output_path)

    size_mb = output_path.stat().st_size / (1024 * 1024)
    click.echo(f"backup written: {output_path} ({size_mb:.2f} MiB)")


@bragi.command("export")
@click.option(
    "--site",
    "site_slug",
    default=None,
    help="Export only this site (slug). Omit to export every site.",
)
@click.option(
    "--output",
    "-o",
    "output_dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Output directory. Defaults to `bragi-export-YYYYMMDD-HHMMSS/` in the CWD.",
)
def export_command(site_slug: str | None, output_dir: Path | None) -> None:
    """Export each site's corpus as a Hugo-shaped tree.

    Per site, writes:

    \b
    - `<slug>/content/posts/<post-slug>.md`: YAML frontmatter
      with `body_markdown` as the body.
    - `<slug>/content/pages/<page-slug>.md`: pages, with `kind`
      and `parent_slug` frontmatter.
    - `<slug>/static/attachments/<storage_key>`: attachment
      bytes, alongside an `attachments.csv` metadata manifest.
    - `<slug>/redirects.csv`: the redirect table.

    Output is deterministic so a second run against an unchanged
    DB yields a byte-identical tree (useful for diffing what
    actually changed since the last snapshot). Round-trips through
    `bragi import hugo` per post.
    """
    if output_dir is None:
        stamp = aware_utcnow().strftime("%Y%m%d-%H%M%S")
        output_dir = Path.cwd() / f"bragi-export-{stamp}"
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    aggregate = ExportResult()
    with SessionLocal() as db:
        query = select(Site).order_by(Site.slug)
        if site_slug:
            query = query.where(Site.slug == site_slug.strip().lower())
        sites = list(db.execute(query).scalars())
        if site_slug and not sites:
            click.echo(f"No site with slug {site_slug!r}.", err=True)
            sys.exit(1)
        for site in sites:
            result = export_site(db, site, output_dir)
            aggregate = ExportResult(
                sites=aggregate.sites + result.sites,
                posts=aggregate.posts + result.posts,
                pages=aggregate.pages + result.pages,
                attachments=aggregate.attachments + result.attachments,
                redirects=aggregate.redirects + result.redirects,
                warnings=aggregate.warnings + result.warnings,
            )
            click.echo(
                f"exported {site.slug}: "
                f"{result.posts} posts, {result.pages} pages, "
                f"{result.attachments} attachments, {result.redirects} redirects"
            )

    click.echo(
        f"wrote {aggregate.sites} site(s) to {output_dir} "
        f"({aggregate.posts} posts, {aggregate.pages} pages, "
        f"{aggregate.attachments} attachments, {aggregate.redirects} redirects)"
    )
    for w in aggregate.warnings:
        click.echo(f"warn: {w}", err=True)
