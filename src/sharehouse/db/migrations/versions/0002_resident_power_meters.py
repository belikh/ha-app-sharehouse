"""Add resident_power_meters table and leading indexes for per-person HA power meters.

Revision ID: 0002_resident_power_meters
Revises: 0001_initial_schema
Create Date: 2026-12-14 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002_resident_power_meters"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS resident_power_meters (
        id TEXT PRIMARY KEY,
        house_id TEXT NOT NULL DEFAULT 'default' REFERENCES house_settings(house_id) ON DELETE CASCADE,
        resident_id TEXT NOT NULL REFERENCES residents(id) ON DELETE CASCADE,
        ha_entity_id TEXT NOT NULL,
        device_label TEXT NOT NULL,
        meter_kind TEXT NOT NULL DEFAULT 'energy_kwh'
            CHECK (meter_kind IN ('energy_kwh', 'power_w')),
        unit_of_measurement TEXT,
        attribution_pct_bps INTEGER NOT NULL DEFAULT 10000
            CHECK (attribution_pct_bps BETWEEN 1 AND 10000),
        is_active INTEGER NOT NULL DEFAULT 1
            CHECK (is_active IN (0, 1)),
        created_by_resident_id TEXT REFERENCES residents(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (house_id, resident_id, ha_entity_id)
    );
    """,
    "CREATE INDEX IF NOT EXISTS idx_resident_power_meters_house_id ON resident_power_meters(house_id);",
    "CREATE INDEX IF NOT EXISTS idx_resident_power_meters_resident_id ON resident_power_meters(resident_id);",
    "CREATE INDEX IF NOT EXISTS idx_resident_power_meters_entity ON resident_power_meters(house_id, ha_entity_id);",
)


def upgrade() -> None:
    for stmt in _DDL_STATEMENTS:
        op.execute(stmt)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_resident_power_meters_entity;")
    op.execute("DROP INDEX IF EXISTS idx_resident_power_meters_resident_id;")
    op.execute("DROP INDEX IF EXISTS idx_resident_power_meters_house_id;")
    op.execute("DROP TABLE IF EXISTS resident_power_meters;")
