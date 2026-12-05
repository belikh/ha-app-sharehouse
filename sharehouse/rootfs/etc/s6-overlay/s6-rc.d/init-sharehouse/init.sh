#!/usr/bin/with-contenv bashio
set -euo pipefail

# 1. Create required persistent and ephemeral directories owned by sharehouse:sharehouse
mkdir -p \
    /data/attachments \
    /data/backup \
    /data/cache \
    /data/tmp \
    /config/vendor_templates \
    /share/sharehouse/bank_imports \
    /run/sharehouse

chown sharehouse:sharehouse /data
chmod 0750 /data
if [ -f /data/options.json ]; then
    chown root:root /data/options.json
    chmod 0600 /data/options.json
fi

chmod 0700 /run/sharehouse /data/attachments /data/backup /data/tmp
chown -R sharehouse:sharehouse \
    /data/attachments \
    /data/backup \
    /data/cache \
    /data/tmp \
    /config/vendor_templates \
    /share/sharehouse/bank_imports \
    /run/sharehouse

# 2. Project 0600 root-only /data/options.json -> /run/sharehouse/runtime-options.json
if [ -f /data/options.json ]; then
    jq '{
        log_level: (.log_level // "info"),
        default_currency: (.default_currency // "AUD"),
        timezone: (.timezone // "Australia/Sydney"),
        mqtt_discovery_enabled: (if .mqtt_discovery_enabled == null then true else .mqtt_discovery_enabled end),
        external_portal_enabled: (if .external_portal_enabled == null then false else .external_portal_enabled end),
        max_upload_mb: (.max_upload_mb // 25),
        ocr_engine: (.ocr_engine // "tesseract"),
        ocr_max_dpi: (.ocr_max_dpi // 300),
        raw_artifact_retention: (.raw_artifact_retention // "90d"),
        bank_import_watch_enabled: (if .bank_import_watch_enabled == null then true else .bank_import_watch_enabled end)
    }' /data/options.json > /run/sharehouse/runtime-options.json
else
    cat <<'EOF' > /run/sharehouse/runtime-options.json
{
  "log_level": "info",
  "default_currency": "AUD",
  "timezone": "Australia/Sydney",
  "mqtt_discovery_enabled": true,
  "external_portal_enabled": false,
  "max_upload_mb": 25,
  "ocr_engine": "tesseract",
  "ocr_max_dpi": 300,
  "raw_artifact_retention": "90d",
  "bank_import_watch_enabled": true
}
EOF
fi

chmod 0600 /run/sharehouse/runtime-options.json
chown sharehouse:sharehouse /run/sharehouse/runtime-options.json

# 3. Initialize /data/.master.key (32 CSPRNG bytes) if absent and passphrase_kek is not active
KEY_MODE="keyfile"
if [ -f /data/vault.db ]; then
    KEY_MODE="$(sqlite3 /data/vault.db "SELECT COALESCE((SELECT key_mode FROM vault_metadata WHERE id = 1), 'keyfile');" 2>/dev/null || echo 'keyfile')"
fi

if [ "${KEY_MODE}" != "passphrase_kek" ] && [ ! -f /data/.master.key ]; then
    /opt/venv/bin/python -c "import os; fd=os.open('/data/.master.key', os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600); os.write(fd, os.urandom(32)); os.close(fd)"
    chmod 0600 /data/.master.key
    chown sharehouse:sharehouse /data/.master.key
fi

# 4. Snapshot-Restore Guard (strictly ONLY when snapshot exists and live DB is absent)
if [ -f /data/backup/sharehouse_snapshot.db ] && [ ! -f /data/sharehouse.db ]; then
    rm -f /data/sharehouse.db-wal /data/sharehouse.db-shm
    mv /data/backup/sharehouse_snapshot.db /data/sharehouse.db
    chmod 0600 /data/sharehouse.db
    chown sharehouse:sharehouse /data/sharehouse.db
    sqlite3 /data/sharehouse.db "PRAGMA integrity_check;" | grep -qx "ok"
fi

if [ -f /data/backup/vault_snapshot.db ] && [ ! -f /data/vault.db ]; then
    rm -f /data/vault.db-wal /data/vault.db-shm
    mv /data/backup/vault_snapshot.db /data/vault.db
    chmod 0600 /data/vault.db
    chown sharehouse:sharehouse /data/vault.db
    sqlite3 /data/vault.db "PRAGMA integrity_check;" | grep -qx "ok"
fi

# Ensure existing DB files belong to sharehouse:sharehouse
for dbfile in /data/sharehouse.db /data/sharehouse.db-wal /data/sharehouse.db-shm /data/vault.db /data/vault.db-wal /data/vault.db-shm /data/.master.key; do
    if [ -e "${dbfile}" ]; then
        chown sharehouse:sharehouse "${dbfile}"
        chmod 0600 "${dbfile}"
    fi
done

# 5. Bootstrap or migrate primary DB as non-root sharehouse user
s6-setuidgid sharehouse /opt/venv/bin/python -m sharehouse.db.engine --migrate
