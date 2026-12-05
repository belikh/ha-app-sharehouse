"""Tests for HA 2026 packaging parity, LF line endings, RuntimeOptions & license exclusions."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

from sharehouse.config import RuntimeOptions, load_runtime_options

ROOT = Path(__file__).resolve().parents[1]


def test_canonical_file_byte_parity_and_no_build_yaml() -> None:
    assert (ROOT / "repository.yaml").read_bytes() == (
        ROOT / "specs" / "repository.yaml"
    ).read_bytes()
    assert (ROOT / "sharehouse" / "config.yaml").read_bytes() == (
        ROOT / "specs" / "config.yaml"
    ).read_bytes()
    assert (ROOT / "sharehouse" / "apparmor.txt").read_bytes() == (
        ROOT / "specs" / "apparmor.txt"
    ).read_bytes()
    assert (ROOT / "src" / "sharehouse" / "db" / "schema.sql").read_bytes() == (
        ROOT / "specs" / "schema.sql"
    ).read_bytes()

    for path in ROOT.rglob("*"):
        if ".venv" in path.parts or ".git" in path.parts:
            continue
        assert path.name != "build.yaml", f"Prohibited build.yaml found: {path}"
        if path.name in {"config.yaml", "config.yml", "config.json"}:
            rel = path.relative_to(ROOT)
            assert (
                rel.parts[0] == "specs"
                or rel == Path("sharehouse/config.yaml")
                or (len(rel.parts) >= 3 and rel.parts[:2] == ("sharehouse", "rootfs"))
            ), f"Misplaced config manifest file: {rel}"


def test_rootfs_unix_lf_and_executables() -> None:
    rootfs = ROOT / "sharehouse" / "rootfs"
    assert rootfs.is_dir()
    for p in rootfs.rglob("*"):
        if p.is_file():
            raw = p.read_bytes()
            assert b"\r" not in raw, f"CRLF byte found in {p}"

    executables = [
        rootfs / "usr" / "local" / "bin" / "backup-pre.sh",
        rootfs / "usr" / "local" / "bin" / "backup-post.sh",
        rootfs / "etc" / "s6-overlay" / "s6-rc.d" / "init-sharehouse" / "init.sh",
        rootfs / "etc" / "s6-overlay" / "s6-rc.d" / "sharehouse" / "run",
        rootfs / "etc" / "s6-overlay" / "s6-rc.d" / "sharehouse" / "finish",
    ]
    for exe in executables:
        assert exe.is_file()
        assert os.access(exe, os.X_OK), f"Script must be executable: {exe}"


def test_pyproject_pytest_safety_and_no_banned_deps() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pytest_opts = pyproject.get("tool", {}).get("pytest", {}).get("ini_options", {})
    assert "addopts" not in pytest_opts
    assert "pythonpath" not in pytest_opts

    deps_raw = " ".join(pyproject["project"]["dependencies"]).lower()
    for banned in ("pymupdf", "fitz", "docling", "paddlepaddle", "paddleocr", "aioimaplib"):
        assert banned not in deps_raw, f"Prohibited dependency {banned} in pyproject.toml"


def test_runtime_options_all_10_options_and_adaptive_ram(tmp_path: Path) -> None:
    opts_file = tmp_path / "runtime-options.json"
    opts_file.write_text(
        """
        {
          "log_level": "debug",
          "default_currency": "NZD",
          "timezone": "Pacific/Auckland",
          "mqtt_discovery_enabled": false,
          "external_portal_enabled": true,
          "max_upload_mb": 40,
          "ocr_engine": "rapidocr",
          "ocr_max_dpi": 300,
          "raw_artifact_retention": "1y",
          "bank_import_watch_enabled": false
        }
        """,
        encoding="utf-8",
    )
    opts = load_runtime_options(options_file=opts_file)
    assert isinstance(opts, RuntimeOptions)
    assert opts.log_level == "debug"
    assert opts.default_currency == "NZD"
    assert opts.timezone == "Pacific/Auckland"
    assert opts.mqtt_discovery_enabled is False
    assert opts.external_portal_enabled is True
    assert opts.max_upload_mb == 40
    assert opts.ocr_engine == "rapidocr"
    assert opts.ocr_max_dpi == 300
    assert opts.raw_artifact_retention == "1y"
    assert opts.bank_import_watch_enabled is False

    # Adaptive RAM safety on 2 GB Raspberry Pi 4
    assert opts.effective_ocr_engine(host_ram_mb=2048) == "tesseract"
    assert opts.effective_ocr_dpi(host_ram_mb=2048) == 200
    assert opts.effective_ocr_engine(host_ram_mb=4096) == "rapidocr"
    assert opts.effective_ocr_dpi(host_ram_mb=4096) == 300
