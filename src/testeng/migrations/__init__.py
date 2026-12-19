"""Alembic migrations, shipped inside the package so installed workers can migrate too.

`upgrade(engine)` brings any database (SQLite or Postgres) to the latest revision. New revision:
    uv run alembic -c src/testeng/migrations/alembic.ini revision --autogenerate -m "..."
"""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config

HERE = Path(__file__).resolve().parent


def config(url: str | None = None) -> Config:
    cfg = Config(str(HERE / "alembic.ini"))
    cfg.set_main_option("script_location", str(HERE))
    if url:
        cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


def upgrade(engine, revision: str = "head") -> None:
    cfg = config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        _adopt_legacy(conn, cfg)
        command.upgrade(cfg, revision)


def _adopt_legacy(conn, cfg: Config) -> None:
    """Databases made before migrations existed (Phases 1-2 used `create_all`) have the original tables but no
    alembic_version. Create the tables they lack, mark them as revision 0001, and let the normal upgrade add the
    columns of later revisions (0002: runs.pr_url)."""
    from sqlalchemy import inspect, text

    from ..adapters.store import Base

    tables = set(inspect(conn).get_table_names())
    if "repos" not in tables:
        return
    # SQLite commits DDL immediately, so a crashed first upgrade can leave an EMPTY alembic_version table (and some
    # new tables) behind: treat that as unversioned too.
    if "alembic_version" in tables and conn.execute(text("SELECT COUNT(*) FROM alembic_version")).scalar():
        return
    missing = [t for name, t in Base.metadata.tables.items() if name not in tables]
    Base.metadata.create_all(conn, tables=missing)
    command.stamp(cfg, "0001")
