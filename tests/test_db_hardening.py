"""Cheap SQLite write-hardening: pragmas, held= logging, write retry."""

from __future__ import annotations

import logging
import time

from sqlalchemy import create_engine, text


def test_settings_defaults_and_env(monkeypatch) -> None:
    from bragi.settings import Settings

    s = Settings()
    assert s.sqlite_busy_timeout_ms == 10000
    assert s.slow_write_warn_ms == 2000
    monkeypatch.setenv("BRAGI_SQLITE_BUSY_TIMEOUT_MS", "12345")
    assert Settings().sqlite_busy_timeout_ms == 12345


def test_pragmas_synchronous_and_busy_timeout(monkeypatch) -> None:
    from bragi.settings import settings

    monkeypatch.setattr(settings, "sqlite_busy_timeout_ms", 7777)
    eng = create_engine("sqlite:///:memory:", future=True)
    with eng.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA synchronous").scalar() == 1  # NORMAL
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == 7777


def test_held_logging_emits_on_write_transaction(monkeypatch) -> None:
    from bragi.core import db
    from bragi.settings import settings

    monkeypatch.setattr(settings, "slow_write_warn_ms", 0)  # any write trips it
    records: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: records.append(record.getMessage())  # type: ignore[method-assign]
    db.slow_write_logger.addHandler(handler)
    try:
        eng = create_engine("sqlite:///:memory:", future=True)
        with eng.begin() as conn:
            conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY)"))
            conn.execute(text("INSERT INTO t (id) VALUES (1)"))
    finally:
        db.slow_write_logger.removeHandler(handler)
    assert any("held=" in m for m in records), records


def test_held_logging_skips_read_only_transaction(monkeypatch) -> None:
    from bragi.core import db
    from bragi.settings import settings

    monkeypatch.setattr(settings, "slow_write_warn_ms", 0)
    records: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: records.append(record.getMessage())  # type: ignore[method-assign]
    db.slow_write_logger.addHandler(handler)
    try:
        eng = create_engine("sqlite:///:memory:", future=True)
        with eng.begin() as conn:
            conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY)"))
        with eng.begin() as conn:  # read-only transaction
            conn.execute(text("SELECT * FROM t")).all()
    finally:
        db.slow_write_logger.removeHandler(handler)
    # The CREATE transaction logs; the SELECT-only transaction does not.
    assert sum("held=" in m for m in records) == 1, records


def test_held_logging_leaves_out_the_time_before_the_lock(monkeypatch) -> None:
    from bragi.core import db
    from bragi.settings import settings

    monkeypatch.setattr(settings, "slow_write_warn_ms", 200)
    records: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: records.append(record.getMessage())  # type: ignore[method-assign]
    db.slow_write_logger.addHandler(handler)
    try:
        eng = create_engine("sqlite:///:memory:", future=True)
        with eng.connect() as conn:
            conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY)"))
            conn.commit()
            conn.execute(text("INSERT INTO t (id) VALUES (1)"))
            time.sleep(0.3)
            conn.rollback()  # never held until a commit
            conn.execute(text("SELECT * FROM t")).all()
            time.sleep(0.3)  # waiting for another website
            conn.execute(text("INSERT INTO t (id) VALUES (1)"))
            conn.commit()
            assert records == []
            conn.execute(text("INSERT INTO t (id) VALUES (2)"))
            time.sleep(0.3)
            conn.execute(text("INSERT INTO t (id) VALUES (3)"))
            conn.commit()
            assert len(records) == 1, records
            conn.rollback()
            conn.execute(text("BEGIN IMMEDIATE"))  # as the editors do
            time.sleep(0.3)
            conn.execute(text("INSERT INTO t (id) VALUES (4)"))
            conn.commit()
    finally:
        db.slow_write_logger.removeHandler(handler)
    assert len(records) == 2, records
