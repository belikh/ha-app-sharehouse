"""Shared fixtures for ShareHouse backend unit and security integration tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from sharehouse.api.app import (
    build_shared_runtime,
    create_core_integration_app,
    create_ingress_app,
    create_portal_app,
)
from sharehouse.config import RuntimeOptions
from sharehouse.security.auth_ingress import HaCoreAuthCache, HaUserRecord


@pytest.fixture()
def tmp_options(tmp_path: Path) -> RuntimeOptions:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return RuntimeOptions(
        data_dir=data_dir,
        database_url=f"sqlite:///{data_dir / 'sharehouse.db'}",
        vault_db_path=data_dir / "vault.db",
        master_key_path=data_dir / ".master.key",
        attachments_dir=data_dir / "attachments",
        backup_dir=data_dir / "backup",
        bank_imports_dir=tmp_path / "share" / "bank_imports",
        vendor_templates_dir=tmp_path / "config" / "vendor_templates",
        static_dir=tmp_path / "static",
        external_portal_enabled=True,
        core_integration_enabled=True,
        supervisor_token="test-supervisor-token-123456",
        max_upload_mb=5,
    )


@pytest.fixture()
def ha_auth_cache() -> HaCoreAuthCache:
    cache = HaCoreAuthCache(supervisor_token="test-supervisor-token-123456")
    cache.seed_users(
        [
            HaUserRecord(
                id="ha-owner-1",
                name="Alice Owner",
                is_owner=True,
                is_admin=True,
                is_active=True,
                username="alice",
            ),
            HaUserRecord(
                id="ha-member-1",
                name="Bob Member",
                is_owner=False,
                is_admin=False,
                is_active=True,
                username="bob",
            ),
            HaUserRecord(
                id="ha-unlinked-1",
                name="Kiosk Tablet",
                is_owner=False,
                is_admin=False,
                is_active=True,
                username="kiosk",
            ),
        ]
    )
    return cache


@pytest.fixture()
def runtime_bundle(tmp_options: RuntimeOptions, ha_auth_cache: HaCoreAuthCache):
    registry, cache, limiter = build_shared_runtime(tmp_options, auth_cache=ha_auth_cache)
    ingress_app = create_ingress_app(
        options=tmp_options,
        registry=registry,
        auth_cache=cache,
        rate_limiter=limiter,
    )
    portal_app = create_portal_app(
        options=tmp_options,
        registry=registry,
        auth_cache=cache,
        rate_limiter=limiter,
    )
    core_app = create_core_integration_app(
        options=tmp_options,
        registry=registry,
        auth_cache=cache,
        rate_limiter=limiter,
    )
    yield {
        "options": tmp_options,
        "registry": registry,
        "auth_cache": cache,
        "rate_limiter": limiter,
        "ingress_app": ingress_app,
        "portal_app": portal_app,
        "core_app": core_app,
    }
    registry.db.close()
    registry.vault.checkpoint_truncate()
