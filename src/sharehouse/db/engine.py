"""SQLite WAL connection factory, 7 mandatory PRAGMAs, BEGIN IMMEDIATE & checkpoint helpers."""

from __future__ import annotations

import argparse
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

if TYPE_CHECKING:
    from alembic.config import Config as AlembicConfig

SCHEMA_SQL_PATH = Path(__file__).resolve().parent / "schema.sql"
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
ALEMBIC_INI_PATH = MIGRATIONS_DIR / "alembic.ini"

MANDATORY_SQLITE_PRAGMAS: tuple[str, ...] = (
    "PRAGMA foreign_keys = ON;",
    "PRAGMA recursive_triggers = ON;",
    "PRAGMA journal_mode = WAL;",
    "PRAGMA synchronous = NORMAL;",
    "PRAGMA busy_timeout = 5000;",
    "PRAGMA wal_autocheckpoint = 1000;",
    "PRAGMA temp_store = MEMORY;",
)


def apply_sqlite_pragmas(dbapi_connection: Any) -> None:
    """Apply all 7 mandatory ShareHouse PRAGMAs on a SQLite connection."""
    cursor = dbapi_connection.cursor()
    try:
        for pragma in MANDATORY_SQLITE_PRAGMAS:
            cursor.execute(pragma)
    finally:
        cursor.close()


@contextmanager
def begin_immediate(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Execute a serialized write transaction with BEGIN IMMEDIATE."""
    if conn.in_transaction:
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    else:
        if conn.in_transaction:
            conn.commit()


class DatabaseManager:
    """Manages primary /data/sharehouse.db (or external Postgres) lifecycle and connections."""

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self._engine: Engine | None = None
        self._session_factory: sessionmaker[Session] | None = None

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite:")

    @property
    def sqlite_path(self) -> Path | None:
        if not self.is_sqlite:
            return None
        if self.database_url.startswith("sqlite:////"):
            return Path("/" + self.database_url.removeprefix("sqlite:////"))
        if self.database_url.startswith("sqlite:///"):
            raw = self.database_url.removeprefix("sqlite:///")
            if raw == ":memory:":
                return None
            return Path(raw)
        return None

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            connect_args: dict[str, Any] = {}
            if self.is_sqlite:
                connect_args = {"check_same_thread": False, "timeout": 5.0}
                path = self.sqlite_path
                if path is not None:
                    path.parent.mkdir(parents=True, exist_ok=True)
            engine = create_engine(
                self.database_url,
                connect_args=connect_args,
                future=True,
                pool_pre_ping=True,
            )
            if self.is_sqlite:

                @event.listens_for(engine, "connect")
                def _on_sqlite_connect(dbapi_conn: Any, _connection_record: Any) -> None:
                    apply_sqlite_pragmas(dbapi_conn)

            self._engine = engine
            self._session_factory = sessionmaker(
                bind=engine,
                expire_on_commit=False,
                autoflush=False,
            )
        return self._engine

    @property
    def session_factory(self) -> sessionmaker[Session]:
        if self._session_factory is None:
            _ = self.engine
        assert self._session_factory is not None
        return self._session_factory

    def open_raw_connection(self) -> sqlite3.Connection:
        """Open a sqlite3 connection with isolation_level=None, Row factory, and 7 PRAGMAs."""
        if not self.is_sqlite:
            raise RuntimeError("open_raw_connection is only supported for SQLite databases")
        path = self.sqlite_path
        target = ":memory:" if path is None else str(path)
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            target,
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        apply_sqlite_pragmas(conn)
        return conn

    @contextmanager
    def raw_connection(self) -> Iterator[sqlite3.Connection]:
        conn = self.open_raw_connection()
        try:
            yield conn
        finally:
            conn.close()

    def _ensure_resident_power_meters_table(self, conn: sqlite3.Connection) -> None:
        """Idempotently add resident_power_meters and leading indexes to upgraded SQLite DBs."""
        with begin_immediate(conn):
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS resident_power_meters (
                    id TEXT PRIMARY KEY,
                    house_id TEXT NOT NULL DEFAULT 'default'
                        REFERENCES house_settings(house_id) ON DELETE CASCADE,
                    resident_id TEXT NOT NULL
                        REFERENCES residents(id) ON DELETE CASCADE,
                    ha_entity_id TEXT NOT NULL,
                    device_label TEXT NOT NULL,
                    meter_kind TEXT NOT NULL DEFAULT 'energy_kwh'
                        CHECK (meter_kind IN ('energy_kwh', 'power_w')),
                    unit_of_measurement TEXT,
                    attribution_pct_bps INTEGER NOT NULL DEFAULT 10000
                        CHECK (attribution_pct_bps BETWEEN 1 AND 10000),
                    is_active INTEGER NOT NULL DEFAULT 1
                        CHECK (is_active IN (0, 1)),
                    created_by_resident_id TEXT
                        REFERENCES residents(id) ON DELETE SET NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (house_id, resident_id, ha_entity_id)
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_resident_power_meters_house_id "
                "ON resident_power_meters(house_id);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_resident_power_meters_resident_id "
                "ON resident_power_meters(resident_id);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_resident_power_meters_entity "
                "ON resident_power_meters(house_id, ha_entity_id);"
            )

    def bootstrap_schema(self) -> None:
        """Create tables/triggers/CoA from bundled schema.sql if not yet initialised."""
        if not self.is_sqlite:
            return
        ddl = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
        with self.raw_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='house_settings';"
            ).fetchone()
            if row is None:
                conn.executescript(ddl)
                apply_sqlite_pragmas(conn)
            else:
                self._ensure_resident_power_meters_table(conn)
        path = self.sqlite_path
        if path is not None and path.exists():
            os.chmod(path, 0o600)

    def checkpoint_truncate(self) -> tuple[int, int, int] | None:
        """Execute PRAGMA wal_checkpoint(TRUNCATE) for cold-backup WAL safety."""
        if not self.is_sqlite:
            return None
        path = self.sqlite_path
        if path is not None and not path.exists():
            return None
        with self.raw_connection() as conn:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
            if row is None:
                return None
            return (int(row[0]), int(row[1]), int(row[2]))

    def vacuum_into(self, dest_path: Path) -> None:
        """Create a consistent point-in-time SQLite snapshot via VACUUM INTO."""
        if not self.is_sqlite:
            raise RuntimeError("vacuum_into is only supported for SQLite databases")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if dest_path.exists():
            dest_path.unlink()
        with self.raw_connection() as conn:
            conn.execute("VACUUM INTO ?;", (str(dest_path),))
        os.chmod(dest_path, 0o600)

    def integrity_check(self) -> str:
        with self.raw_connection() as conn:
            row = conn.execute("PRAGMA integrity_check;").fetchone()
            return str(row[0]) if row is not None else "unknown"

    def foreign_key_check(self) -> list[tuple[Any, ...]]:
        with self.raw_connection() as conn:
            rows = conn.execute("PRAGMA foreign_key_check;").fetchall()
            return [tuple(r) for r in rows]

    def ping(self) -> bool:
        try:
            if self.is_sqlite:
                with self.raw_connection() as conn:
                    conn.execute("SELECT 1;").fetchone()
            else:
                with self.engine.connect() as conn:
                    conn.exec_driver_sql("SELECT 1;")
            return True
        except Exception:
            return False

    def build_alembic_config(self) -> AlembicConfig:
        from alembic.config import Config as AlembicConfig

        cfg = AlembicConfig(str(ALEMBIC_INI_PATH))
        cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
        cfg.set_main_option("sqlalchemy.url", self.database_url)
        return cfg

    def run_migrations(self, backup_dir: Path | None = None) -> None:
        """Bootstrap schema and apply any pending Alembic migrations with pre-migrate snapshot."""
        from alembic import command
        from alembic.runtime.migration import MigrationContext
        from alembic.script import ScriptDirectory

        self.bootstrap_schema()
        cfg = self.build_alembic_config()
        script = ScriptDirectory.from_config(cfg)
        head_rev = script.get_current_head()

        with self.engine.connect() as conn:
            context = MigrationContext.configure(conn)
            current_rev = context.get_current_revision()

        if current_rev is None:
            command.stamp(cfg, "head")
            return

        if head_rev is not None and current_rev != head_rev:
            if self.is_sqlite and backup_dir is not None and self.sqlite_path is not None:
                snapshot = backup_dir / f"pre_migrate_{current_rev}.db"
                self.vacuum_into(snapshot)
            command.upgrade(cfg, "head")

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None
            self._session_factory = None
        self.checkpoint_truncate()


def _main() -> None:
    parser = argparse.ArgumentParser(description="ShareHouse DB management CLI")
    parser.add_argument("--migrate", action="store_true", help="Bootstrap & migrate DB to head")
    args = parser.parse_args()
    if args.migrate:
        from sharehouse.config import load_runtime_options

        opts = load_runtime_options()
        mgr = DatabaseManager(opts.resolved_database_url)
        try:
            mgr.run_migrations(backup_dir=opts.resolved_backup_dir)
        finally:
            mgr.close()


if __name__ == "__main__":
    _main()
