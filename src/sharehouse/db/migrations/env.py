"""Alembic migration environment with SQLite render_as_batch=True and FK checks."""

from __future__ import annotations

from alembic import context
from sqlalchemy import engine_from_config, pool

from sharehouse.db.engine import apply_sqlite_pragmas

config = context.config


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=None,
        literal_binds=True,
        render_as_batch=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        is_sqlite = connection.dialect.name == "sqlite"
        if is_sqlite:
            dbapi_conn = connection.connection.dbapi_connection
            apply_sqlite_pragmas(dbapi_conn)
            # Disable FKs strictly around batch table rebuilds without triggering SQLAlchemy autobegin
            if dbapi_conn is not None:
                dbapi_conn.execute("PRAGMA foreign_keys = OFF;")

        context.configure(
            connection=connection,
            target_metadata=None,
            render_as_batch=True,
        )

        with context.begin_transaction():
            context.run_migrations()
            if is_sqlite:
                fk_violations = connection.exec_driver_sql("PRAGMA foreign_key_check;").fetchall()
                if fk_violations:
                    raise RuntimeError(f"Foreign key violations after migration: {fk_violations}")

        if connection.in_transaction():
            connection.commit()

        if is_sqlite and connection.connection.dbapi_connection is not None:
            connection.connection.dbapi_connection.execute("PRAGMA foreign_keys = ON;")


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
