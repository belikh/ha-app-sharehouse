"""Runtime configuration loader mapping all 10 specs/config.yaml options."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

LogLevelType = Literal["trace", "debug", "info", "notice", "warning", "error", "fatal"]
OcrEngineType = Literal["disabled", "tesseract", "rapidocr"]
RetentionType = Literal["0d", "90d", "1y", "7y"]

_LOG_LEVEL_MAP: dict[str, int] = {
    "trace": logging.DEBUG,
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "notice": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "fatal": logging.CRITICAL,
}


def detect_host_ram_mb() -> int:
    """Return total host RAM in MiB from /proc/meminfo, defaulting safely to 4096."""
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        return int(parts[1]) // 1024
        except OSError:
            pass
    return 4096


class RuntimeOptions(BaseModel):
    """Typed configuration matching specs/config.yaml options + runtime path bindings."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # 10 canonical specs/config.yaml options
    log_level: LogLevelType = "info"
    default_currency: str = Field(default="AUD", pattern=r"^[A-Z]{3}$")
    timezone: str = "Australia/Sydney"
    mqtt_discovery_enabled: bool = True
    external_portal_enabled: bool = False
    max_upload_mb: int = Field(default=25, ge=5, le=50)
    ocr_engine: OcrEngineType = "tesseract"
    ocr_max_dpi: int = Field(default=300, ge=150, le=300)
    raw_artifact_retention: RetentionType = "90d"
    bank_import_watch_enabled: bool = True

    # Runtime storage & network configuration
    data_dir: Path = Path("/data")
    database_url: str | None = None
    vault_db_path: Path | None = None
    master_key_path: Path | None = None
    attachments_dir: Path | None = None
    backup_dir: Path | None = None
    bank_imports_dir: Path = Path("/share/sharehouse/bank_imports")
    vendor_templates_dir: Path = Path("/config/vendor_templates")
    static_dir: Path = Path("/app/static")
    runtime_options_path: Path = Path("/run/sharehouse/runtime-options.json")

    ingress_port: int = 8099
    portal_port: int = 8098
    core_integration_port: int = 8097
    ingress_allowed_ips: frozenset[str] = frozenset({"172.30.32.2"})
    core_allowed_ips: frozenset[str] = frozenset({"172.30.32.1"})

    supervisor_url: str = "http://supervisor"
    supervisor_token: str | None = None
    ha_auth_api_enabled: bool = True
    core_integration_enabled: bool = False
    backup_mode: Literal["cold", "hot"] = "cold"

    # Standalone Docker Compose mode (Sprint 14 — zero Supervisor dependency)
    standalone_mode: bool = False
    ha_url: str | None = None
    ha_long_lived_token: str | None = None

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown IANA timezone: {value!r}") from exc
        return value

    @field_validator("ha_url", mode="before")
    @classmethod
    def _normalise_ha_url(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip().rstrip("/")
        return cleaned or None

    @field_validator("ha_long_lived_token", mode="before")
    @classmethod
    def _normalise_ha_long_lived_token(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @model_validator(mode="after")
    def _apply_standalone_defaults(self) -> RuntimeOptions:
        if self.standalone_mode:
            if "external_portal_enabled" not in self.model_fields_set:
                self.external_portal_enabled = True
            if "ha_auth_api_enabled" not in self.model_fields_set and not self.supervisor_token:
                self.ha_auth_api_enabled = False
        return self

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        db_path = self.data_dir / "sharehouse.db"
        return f"sqlite:///{db_path}"

    @property
    def resolved_sqlite_path(self) -> Path | None:
        url = self.resolved_database_url
        if url.startswith("sqlite:///"):
            raw = url.removeprefix("sqlite:///")
            if raw == ":memory:":
                return None
            return Path(raw)
        return None

    @property
    def resolved_vault_db_path(self) -> Path:
        return self.vault_db_path or (self.data_dir / "vault.db")

    @property
    def resolved_master_key_path(self) -> Path:
        return self.master_key_path or (self.data_dir / ".master.key")

    @property
    def resolved_attachments_dir(self) -> Path:
        return self.attachments_dir or (self.data_dir / "attachments")

    @property
    def resolved_backup_dir(self) -> Path:
        return self.backup_dir or (self.data_dir / "backup")

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def zoneinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def python_log_level(self) -> int:
        return _LOG_LEVEL_MAP[self.log_level]

    def effective_ocr_engine(self, host_ram_mb: int | None = None) -> OcrEngineType:
        ram = detect_host_ram_mb() if host_ram_mb is None else host_ram_mb
        if self.ocr_engine == "rapidocr" and ram < 4096:
            return "tesseract"
        return self.ocr_engine

    def effective_ocr_dpi(self, host_ram_mb: int | None = None) -> int:
        ram = detect_host_ram_mb() if host_ram_mb is None else host_ram_mb
        if ram <= 2560:
            return min(self.ocr_max_dpi, 200)
        return self.ocr_max_dpi


def _parse_bool_env(raw: str | None) -> bool | None:
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    return None


def load_runtime_options(
    options_file: Path | None = None,
    overrides: dict[str, Any] | None = None,
) -> RuntimeOptions:
    """Load RuntimeOptions from /run/sharehouse/runtime-options.json + env + overrides."""
    path = options_file or Path(
        os.environ.get("SHAREHOUSE_RUNTIME_OPTIONS", "/run/sharehouse/runtime-options.json")
    )
    payload: dict[str, Any] = {}
    if path.exists():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            payload.update(loaded)

    env_map: dict[str, Any] = {}
    if "SHAREHOUSE_LOG_LEVEL" in os.environ:
        env_map["log_level"] = os.environ["SHAREHOUSE_LOG_LEVEL"]
    if "SHAREHOUSE_DEFAULT_CURRENCY" in os.environ:
        env_map["default_currency"] = os.environ["SHAREHOUSE_DEFAULT_CURRENCY"]
    if "SHAREHOUSE_TIMEZONE" in os.environ:
        env_map["timezone"] = os.environ["SHAREHOUSE_TIMEZONE"]
    if (b := _parse_bool_env(os.environ.get("SHAREHOUSE_MQTT_DISCOVERY_ENABLED"))) is not None:
        env_map["mqtt_discovery_enabled"] = b
    if (b := _parse_bool_env(os.environ.get("SHAREHOUSE_EXTERNAL_PORTAL_ENABLED"))) is not None:
        env_map["external_portal_enabled"] = b
    if "SHAREHOUSE_MAX_UPLOAD_MB" in os.environ:
        env_map["max_upload_mb"] = int(os.environ["SHAREHOUSE_MAX_UPLOAD_MB"])
    if "SHAREHOUSE_OCR_ENGINE" in os.environ:
        env_map["ocr_engine"] = os.environ["SHAREHOUSE_OCR_ENGINE"]
    if "SHAREHOUSE_OCR_MAX_DPI" in os.environ:
        env_map["ocr_max_dpi"] = int(os.environ["SHAREHOUSE_OCR_MAX_DPI"])
    if "SHAREHOUSE_RAW_ARTIFACT_RETENTION" in os.environ:
        env_map["raw_artifact_retention"] = os.environ["SHAREHOUSE_RAW_ARTIFACT_RETENTION"]
    if (b := _parse_bool_env(os.environ.get("SHAREHOUSE_BANK_IMPORT_WATCH_ENABLED"))) is not None:
        env_map["bank_import_watch_enabled"] = b

    if "SHAREHOUSE_DATA_DIR" in os.environ:
        env_map["data_dir"] = Path(os.environ["SHAREHOUSE_DATA_DIR"])
    if "SHAREHOUSE_DATABASE_URL" in os.environ:
        env_map["database_url"] = os.environ["SHAREHOUSE_DATABASE_URL"]
    if "SHAREHOUSE_VAULT_DB_PATH" in os.environ:
        env_map["vault_db_path"] = Path(os.environ["SHAREHOUSE_VAULT_DB_PATH"])
    if "SHAREHOUSE_MASTER_KEY_PATH" in os.environ:
        env_map["master_key_path"] = Path(os.environ["SHAREHOUSE_MASTER_KEY_PATH"])
    if "SHAREHOUSE_ATTACHMENTS_DIR" in os.environ:
        env_map["attachments_dir"] = Path(os.environ["SHAREHOUSE_ATTACHMENTS_DIR"])
    if "SHAREHOUSE_BACKUP_DIR" in os.environ:
        env_map["backup_dir"] = Path(os.environ["SHAREHOUSE_BACKUP_DIR"])
    if "SHAREHOUSE_BANK_IMPORTS_DIR" in os.environ:
        env_map["bank_imports_dir"] = Path(os.environ["SHAREHOUSE_BANK_IMPORTS_DIR"])
    if "SHAREHOUSE_VENDOR_TEMPLATES_DIR" in os.environ:
        env_map["vendor_templates_dir"] = Path(os.environ["SHAREHOUSE_VENDOR_TEMPLATES_DIR"])
    if "SHAREHOUSE_STATIC_DIR" in os.environ:
        env_map["static_dir"] = Path(os.environ["SHAREHOUSE_STATIC_DIR"])
    if "SHAREHOUSE_INGRESS_PORT" in os.environ:
        env_map["ingress_port"] = int(os.environ["SHAREHOUSE_INGRESS_PORT"])
    if "SHAREHOUSE_PORTAL_PORT" in os.environ:
        env_map["portal_port"] = int(os.environ["SHAREHOUSE_PORTAL_PORT"])
    if "SUPERVISOR_TOKEN" in os.environ:
        env_map["supervisor_token"] = os.environ["SUPERVISOR_TOKEN"].strip() or None
    if "SHAREHOUSE_SUPERVISOR_URL" in os.environ:
        env_map["supervisor_url"] = os.environ["SHAREHOUSE_SUPERVISOR_URL"]
    if (b := _parse_bool_env(os.environ.get("SHAREHOUSE_CORE_INTEGRATION_ENABLED"))) is not None:
        env_map["core_integration_enabled"] = b

    raw_standalone = (
        os.environ.get("STANDALONE_MODE")
        if "STANDALONE_MODE" in os.environ
        else os.environ.get("SHAREHOUSE_STANDALONE_MODE")
    )
    if (b := _parse_bool_env(raw_standalone)) is not None:
        env_map["standalone_mode"] = b

    raw_ha_url = (
        os.environ.get("HA_URL") if "HA_URL" in os.environ else os.environ.get("SHAREHOUSE_HA_URL")
    )
    if raw_ha_url is not None:
        env_map["ha_url"] = raw_ha_url.strip().rstrip("/") or None

    raw_ha_llat = (
        os.environ.get("HA_LONG_LIVED_TOKEN")
        if "HA_LONG_LIVED_TOKEN" in os.environ
        else os.environ.get("SHAREHOUSE_HA_LONG_LIVED_TOKEN")
    )
    if raw_ha_llat is not None:
        env_map["ha_long_lived_token"] = raw_ha_llat.strip() or None

    explicit_portal_setting = "external_portal_enabled" in env_map or (
        overrides is not None and "external_portal_enabled" in overrides
    )

    payload.update(env_map)
    if overrides:
        payload.update(overrides)
    if payload.get("standalone_mode") is True and not explicit_portal_setting:
        payload.pop("external_portal_enabled", None)
    return RuntimeOptions.model_validate(payload)
