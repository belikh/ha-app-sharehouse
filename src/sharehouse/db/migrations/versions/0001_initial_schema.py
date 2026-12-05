"""Initial canonical ShareHouse SQLite schema baseline.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-05 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name == "sqlite":
        exists = conn.exec_driver_sql(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='house_settings';"
        ).fetchone()
        if exists is None:
            schema_sql = (Path(__file__).resolve().parents[2] / "schema.sql").read_text(
                encoding="utf-8"
            )
            raw_conn = conn.connection.dbapi_connection
            if raw_conn is not None:
                raw_conn.executescript(schema_sql)


def downgrade() -> None:
    pass
