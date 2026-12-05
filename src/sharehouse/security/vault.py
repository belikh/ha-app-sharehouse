"""AES-256-GCM encrypted /data/vault.db with Key Mode 1 (keyfile) and Key Mode 2 (Argon2id KEK)."""

from __future__ import annotations

import os
import secrets
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

from argon2.low_level import Type as Argon2Type
from argon2.low_level import hash_secret_raw
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from sharehouse.schemas.common import VaultCategory, VaultSecretMetadata
from sharehouse.security.log_scrubber import LogScrubber

VAULT_CATEGORIES: tuple[VaultCategory, ...] = (
    "email_imap",
    "email_oauth",
    "bank_up",
    "bank_cdr",
    "webhook_hmac",
    "llm_api",
    "pdf_password",
    "portal_signing",
    "audit_signing",
    "core_integration",
)

_VAULT_DDL = """
PRAGMA foreign_keys = ON;
PRAGMA recursive_triggers = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA wal_autocheckpoint = 1000;
PRAGMA temp_store = MEMORY;

CREATE TABLE IF NOT EXISTS vault_metadata (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    key_mode TEXT NOT NULL DEFAULT 'keyfile' CHECK (key_mode IN ('keyfile', 'passphrase_kek')),
    active_key_version INTEGER NOT NULL DEFAULT 1 CHECK (active_key_version >= 1),
    kdf_algorithm TEXT NOT NULL DEFAULT 'argon2id',
    kdf_salt BLOB CHECK (kdf_salt IS NULL OR length(kdf_salt) = 16),
    kdf_time_cost INTEGER NOT NULL DEFAULT 3,
    kdf_memory_cost_kib INTEGER NOT NULL DEFAULT 65536,
    kdf_parallelism INTEGER NOT NULL DEFAULT 1,
    wrapped_dek_nonce BLOB CHECK (wrapped_dek_nonce IS NULL OR length(wrapped_dek_nonce) = 12),
    wrapped_dek_ciphertext_and_tag BLOB,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vault_secrets (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL CHECK (
        category IN (
            'email_imap', 'email_oauth', 'bank_up', 'bank_cdr',
            'webhook_hmac', 'llm_api', 'pdf_password',
            'portal_signing', 'audit_signing', 'core_integration'
        )
    ),
    label TEXT NOT NULL,
    key_version INTEGER NOT NULL DEFAULT 1 CHECK (key_version >= 1),
    nonce BLOB NOT NULL CHECK (length(nonce) = 12),
    ciphertext_and_tag BLOB NOT NULL CHECK (length(ciphertext_and_tag) >= 16),
    masked_hint TEXT NOT NULL,
    expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_vault_secrets_category ON vault_secrets(category);
CREATE INDEX IF NOT EXISTS idx_vault_secrets_expires ON vault_secrets(expires_at) WHERE expires_at IS NOT NULL;
"""


class VaultError(Exception):
    """Base vault error."""


class VaultLockedError(VaultError):
    """Raised when Key Mode 2 vault has not been unlocked in RAM."""


class VaultAuthError(VaultError):
    """Raised when passphrase unlock fails authentication tag verification."""


class VaultNotFoundError(VaultError):
    """Raised when a requested secret ID does not exist."""


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def mask_secret(value: str) -> str:
    if len(value) <= 4:
        return "****"
    return f"****{value[-4:]}"


def _build_aad(category: str, secret_id: str, key_version: int) -> bytes:
    return f"sharehouse:vault:v1:{category}:{secret_id}:{key_version}".encode()


def _derive_argon2id_kek(
    passphrase: str,
    salt: bytes,
    *,
    time_cost: int = 3,
    memory_cost: int = 65536,
    parallelism: int = 1,
) -> bytes:
    return hash_secret_raw(
        secret=passphrase.encode("utf-8"),
        salt=salt,
        time_cost=time_cost,
        memory_cost=memory_cost,
        parallelism=parallelism,
        hash_len=32,
        type=Argon2Type.ID,
    )


class SecretVault:
    """Encrypted credential store backed by AES-256-GCM in /data/vault.db."""

    def __init__(
        self,
        vault_db_path: Path,
        master_key_path: Path,
        scrubber: LogScrubber | None = None,
    ) -> None:
        self.vault_db_path = vault_db_path
        self.master_key_path = master_key_path
        self.scrubber = scrubber or LogScrubber()
        self._lock = threading.RLock()
        self._dek: bytes | None = None
        self._key_mode: str = "keyfile"

    def _connect(self) -> sqlite3.Connection:
        self.vault_db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.vault_db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            PRAGMA foreign_keys = ON;
            PRAGMA recursive_triggers = ON;
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous = NORMAL;
            PRAGMA busy_timeout = 5000;
            PRAGMA wal_autocheckpoint = 1000;
            PRAGMA temp_store = MEMORY;
            """
        )
        return conn

    def initialize(self) -> None:
        """Create /data/vault.db schema and load DEK in Key Mode 1 (or stay locked in Mode 2)."""
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(_VAULT_DDL)
                row = conn.execute("SELECT * FROM vault_metadata WHERE id = 1;").fetchone()
                if row is None:
                    now = utc_now_iso()
                    conn.execute(
                        """
                        INSERT INTO vault_metadata (id, key_mode, active_key_version, updated_at)
                        VALUES (1, 'keyfile', 1, ?);
                        """,
                        (now,),
                    )
                    self._key_mode = "keyfile"
                else:
                    self._key_mode = str(row["key_mode"])
            finally:
                conn.close()

            if self.vault_db_path.exists():
                os.chmod(self.vault_db_path, 0o600)

            if self._key_mode == "keyfile":
                self._dek = self._load_or_create_keyfile()
            else:
                self._dek = None

    def _load_or_create_keyfile(self) -> bytes:
        self.master_key_path.parent.mkdir(parents=True, exist_ok=True)
        if self.master_key_path.exists():
            dek = self.master_key_path.read_bytes()
            if len(dek) != 32:
                raise VaultError(f"Invalid master key length at {self.master_key_path}")
            os.chmod(self.master_key_path, 0o600)
            return dek

        dek = secrets.token_bytes(32)
        fd = os.open(
            str(self.master_key_path),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        try:
            os.write(fd, dek)
        finally:
            os.close(fd)
        os.chmod(self.master_key_path, 0o600)
        return dek

    @property
    def key_mode(self) -> str:
        with self._lock:
            return self._key_mode

    @property
    def is_locked(self) -> bool:
        with self._lock:
            return self._dek is None

    def _require_dek(self) -> bytes:
        if self._dek is None:
            raise VaultLockedError("Vault is locked; admin unlock via :8099 is required")
        return self._dek

    def enable_passphrase_kek(self, passphrase: str) -> None:
        """Switch vault from Key Mode 1 (keyfile) to Key Mode 2 (Argon2id-wrapped DEK)."""
        if len(passphrase) < 12:
            raise ValueError("Passphrase must be at least 12 characters")
        with self._lock:
            dek = self._dek or self._load_or_create_keyfile()
            salt = secrets.token_bytes(16)
            kek = _derive_argon2id_kek(
                passphrase, salt, time_cost=3, memory_cost=65536, parallelism=1
            )
            nonce = secrets.token_bytes(12)
            wrapped = AESGCM(kek).encrypt(nonce, dek, b"sharehouse:vault:kek:v1")
            now = utc_now_iso()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    UPDATE vault_metadata
                       SET key_mode = 'passphrase_kek',
                           kdf_algorithm = 'argon2id',
                           kdf_salt = ?,
                           kdf_time_cost = 3,
                           kdf_memory_cost_kib = 65536,
                           kdf_parallelism = 1,
                           wrapped_dek_nonce = ?,
                           wrapped_dek_ciphertext_and_tag = ?,
                           updated_at = ?
                     WHERE id = 1;
                    """,
                    (salt, nonce, wrapped, now),
                )
                conn.commit()
            finally:
                conn.close()
            self._key_mode = "passphrase_kek"
            self._dek = dek
            if self.master_key_path.exists():
                self.master_key_path.unlink()

    def lock(self) -> None:
        """Clear in-memory DEK (used on restart simulation or explicit lock in Key Mode 2)."""
        with self._lock:
            if self._key_mode != "passphrase_kek":
                raise VaultError("Cannot lock vault in keyfile mode")
            self._dek = None

    def unlock(self, passphrase: str) -> None:
        """Derive Argon2id KEK and unwrap DEK into RAM."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM vault_metadata WHERE id = 1;").fetchone()
            finally:
                conn.close()
            if row is None:
                raise VaultError("Vault metadata missing")
            if row["key_mode"] == "keyfile":
                self._dek = self._load_or_create_keyfile()
                return
            salt = bytes(row["kdf_salt"])
            nonce = bytes(row["wrapped_dek_nonce"])
            wrapped = bytes(row["wrapped_dek_ciphertext_and_tag"])
            kek = _derive_argon2id_kek(
                passphrase,
                salt,
                time_cost=int(row["kdf_time_cost"]),
                memory_cost=int(row["kdf_memory_cost_kib"]),
                parallelism=int(row["kdf_parallelism"]),
            )
            try:
                dek = AESGCM(kek).decrypt(nonce, wrapped, b"sharehouse:vault:kek:v1")
            except InvalidTag as exc:
                raise VaultAuthError("Invalid vault unlock passphrase") from exc
            self._dek = dek
            self._key_mode = "passphrase_kek"

    def list_metadata(self, category: VaultCategory | None = None) -> list[VaultSecretMetadata]:
        with self._lock:
            self._require_dek()
            conn = self._connect()
            try:
                if category is not None:
                    rows = conn.execute(
                        """
                        SELECT id, category, label, masked_hint, key_version, expires_at, updated_at
                        FROM vault_secrets
                        WHERE category = ?
                        ORDER BY updated_at DESC, id ASC;
                        """,
                        (category,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT id, category, label, masked_hint, key_version, expires_at, updated_at
                        FROM vault_secrets
                        ORDER BY updated_at DESC, id ASC;
                        """
                    ).fetchall()
            finally:
                conn.close()
            return [
                VaultSecretMetadata(
                    id=str(r["id"]),
                    category=r["category"],
                    label=str(r["label"]),
                    masked_hint=str(r["masked_hint"]),
                    has_secret=True,
                    key_version=int(r["key_version"]),
                    expires_at=r["expires_at"],
                    updated_at=str(r["updated_at"]),
                )
                for r in rows
            ]

    def create_secret(
        self,
        *,
        category: VaultCategory,
        label: str,
        plaintext_value: str,
        expires_at: str | None = None,
        secret_id: str | None = None,
    ) -> VaultSecretMetadata:
        if category not in VAULT_CATEGORIES:
            raise ValueError(f"Unsupported vault category: {category!r}")
        if not plaintext_value:
            raise ValueError("plaintext_value must not be empty")
        with self._lock:
            dek = self._require_dek()
            sid = secret_id or f"sec_{uuid.uuid4().hex}"
            key_version = 1
            nonce = secrets.token_bytes(12)
            aad = _build_aad(category, sid, key_version)
            ciphertext_and_tag = AESGCM(dek).encrypt(nonce, plaintext_value.encode("utf-8"), aad)
            masked = mask_secret(plaintext_value)
            now = utc_now_iso()

            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                conn.execute(
                    """
                    INSERT INTO vault_secrets (
                        id, category, label, key_version, nonce, ciphertext_and_tag,
                        masked_hint, expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        sid,
                        category,
                        label,
                        key_version,
                        nonce,
                        ciphertext_and_tag,
                        masked,
                        expires_at,
                        now,
                        now,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            self.scrubber.register_secret(plaintext_value)
            return VaultSecretMetadata(
                id=sid,
                category=category,
                label=label,
                masked_hint=masked,
                has_secret=True,
                key_version=key_version,
                expires_at=expires_at,
                updated_at=now,
            )

    def rotate_secret(
        self,
        secret_id: str,
        *,
        plaintext_value: str,
        expires_at: str | None = None,
    ) -> VaultSecretMetadata:
        if not plaintext_value:
            raise ValueError("plaintext_value must not be empty")
        with self._lock:
            dek = self._require_dek()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT category, label, key_version FROM vault_secrets WHERE id = ?;",
                    (secret_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    raise VaultNotFoundError(f"Vault secret {secret_id!r} not found")
                category = str(row["category"])
                label = str(row["label"])
                new_version = int(row["key_version"]) + 1
                nonce = secrets.token_bytes(12)
                aad = _build_aad(category, secret_id, new_version)
                ciphertext_and_tag = AESGCM(dek).encrypt(
                    nonce, plaintext_value.encode("utf-8"), aad
                )
                masked = mask_secret(plaintext_value)
                now = utc_now_iso()
                conn.execute(
                    """
                    UPDATE vault_secrets
                       SET key_version = ?,
                           nonce = ?,
                           ciphertext_and_tag = ?,
                           masked_hint = ?,
                           expires_at = ?,
                           updated_at = ?
                     WHERE id = ?;
                    """,
                    (new_version, nonce, ciphertext_and_tag, masked, expires_at, now, secret_id),
                )
                conn.commit()
            finally:
                conn.close()

            self.scrubber.register_secret(plaintext_value)
            return VaultSecretMetadata(
                id=secret_id,
                category=category,
                label=label,
                masked_hint=masked,
                has_secret=True,
                key_version=new_version,
                expires_at=expires_at,
                updated_at=now,
            )

    def delete_secret(self, secret_id: str) -> None:
        with self._lock:
            self._require_dek()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cur = conn.execute("DELETE FROM vault_secrets WHERE id = ?;", (secret_id,))
                if cur.rowcount == 0:
                    conn.rollback()
                    raise VaultNotFoundError(f"Vault secret {secret_id!r} not found")
                conn.commit()
            finally:
                conn.close()

    def get_secret_plaintext(self, secret_id: str) -> str:
        """Internal backend accessor for decrypted secrets. Never expose over HTTP."""
        with self._lock:
            dek = self._require_dek()
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT category, key_version, nonce, ciphertext_and_tag
                    FROM vault_secrets
                    WHERE id = ?;
                    """,
                    (secret_id,),
                ).fetchone()
            finally:
                conn.close()
            if row is None:
                raise VaultNotFoundError(f"Vault secret {secret_id!r} not found")
            aad = _build_aad(str(row["category"]), secret_id, int(row["key_version"]))
            pt = AESGCM(dek).decrypt(bytes(row["nonce"]), bytes(row["ciphertext_and_tag"]), aad)
            val = pt.decode("utf-8")
            self.scrubber.register_secret(val)
            return val

    def list_plaintexts_by_category(self, category: VaultCategory) -> list[tuple[str, str]]:
        """Internal helper returning [(secret_id, plaintext)] for token matching (e.g. BearerAuth)."""
        return [(sid, pt) for sid, _label, pt in self.list_entries_by_category(category)]

    def list_entries_by_category(self, category: VaultCategory) -> list[tuple[str, str, str]]:
        """Internal helper returning [(secret_id, label, plaintext)] for scoped matching."""
        with self._lock:
            self._require_dek()
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT id, label FROM vault_secrets WHERE category = ?;",
                    (category,),
                ).fetchall()
            finally:
                conn.close()
            return [
                (str(r["id"]), str(r["label"]), self.get_secret_plaintext(str(r["id"])))
                for r in rows
            ]

    def get_or_create_system_secret(
        self,
        *,
        secret_id: str,
        category: VaultCategory,
        label: str,
        num_bytes: int = 32,
    ) -> bytes:
        """Return deterministic-id system key bytes, creating them in vault if absent."""
        with self._lock:
            self._require_dek()
            try:
                raw_hex = self.get_secret_plaintext(secret_id)
                return bytes.fromhex(raw_hex)
            except VaultNotFoundError:
                raw = secrets.token_bytes(num_bytes)
                self.create_secret(
                    category=category,
                    label=label,
                    plaintext_value=raw.hex(),
                    secret_id=secret_id,
                )
                return raw

    def get_audit_signing_key(self) -> bytes:
        return self.get_or_create_system_secret(
            secret_id="sys_audit_signing_key",
            category="audit_signing",
            label="Audit Log HMAC-SHA256 Signing Key",
            num_bytes=32,
        )

    def checkpoint_truncate(self) -> None:
        if not self.vault_db_path.exists():
            return
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            finally:
                conn.close()
