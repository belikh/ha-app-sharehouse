#!/usr/bin/env bash
set -euo pipefail

mkdir -p /data/backup

if [ -f /data/sharehouse.db ]; then
    rm -f /data/backup/sharehouse_snapshot.db
    sqlite3 /data/sharehouse.db "PRAGMA busy_timeout=5000; VACUUM INTO '/data/backup/sharehouse_snapshot.db';"
    chmod 0600 /data/backup/sharehouse_snapshot.db
    chown sharehouse:sharehouse /data/backup/sharehouse_snapshot.db || true
fi

if [ -f /data/vault.db ]; then
    rm -f /data/backup/vault_snapshot.db
    sqlite3 /data/vault.db "PRAGMA busy_timeout=5000; VACUUM INTO '/data/backup/vault_snapshot.db';"
    chmod 0600 /data/backup/vault_snapshot.db
    chown sharehouse:sharehouse /data/backup/vault_snapshot.db || true
fi
