#!/usr/bin/env python3
"""Standalone hardware soak and benchmark harness for HA Green and Raspberry Pi 4.

Validates ShareHouse performance and memory ceilings from
docs/09-implementation-roadmap-and-testing-plan.md (Section 5.1):
  - Idle RSS <= 120 MB (clean standalone runtime boot + /api/health)
  - 3-page Tesseract 5 OCR peak RSS <= 300 MB (HA Green 300 DPI) / <= 250 MB (RPi 4 200 DPI)
  - ReportLab archival settlement PDF render latency < 300 ms
  - SQLite WAL write throughput, PRAGMA wal_checkpoint(TRUNCATE) timing, and eMMC write stats
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import io
import json
import math
import os
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Ensure src/ is importable when running directly from a repository checkout
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if _SRC_DIR.is_dir() and str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))


@dataclass(frozen=True)
class HardwareProfile:
    name: str
    description: str
    host_ram_mb: int
    idle_rss_limit_mb: float
    ocr_peak_rss_limit_mb: float
    pdf_latency_limit_ms: float
    checkpoint_limit_ms: float = 5000.0
    soak_drift_limit_mb: float = 10.0


PROFILES: dict[str, HardwareProfile] = {
    "ha-green": HardwareProfile(
        name="ha-green",
        description="Home Assistant Green (4 GB RAM, 32 GB eMMC, 300 DPI OCR)",
        host_ram_mb=4096,
        idle_rss_limit_mb=120.0,
        ocr_peak_rss_limit_mb=300.0,
        pdf_latency_limit_ms=300.0,
    ),
    "rpi4": HardwareProfile(
        name="rpi4",
        description="Raspberry Pi 4 (2 GB RAM floor, adaptive 200 DPI OCR)",
        host_ram_mb=2048,
        idle_rss_limit_mb=120.0,
        ocr_peak_rss_limit_mb=250.0,
        pdf_latency_limit_ms=300.0,
    ),
}


def read_proc_status_kb() -> dict[str, int]:
    """Read VmRSS and VmHWM (in KiB) from /proc/self/status on Linux."""
    metrics: dict[str, int] = {}
    status_path = Path("/proc/self/status")
    if not status_path.exists():
        return metrics
    try:
        for line in status_path.read_text(encoding="utf-8").splitlines():
            if line.startswith(("VmRSS:", "VmHWM:")):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    metrics[parts[0].rstrip(":")] = int(parts[1])
    except OSError:
        return metrics
    return metrics


def read_current_rss_mb() -> float:
    """Return current resident set size in MiB."""
    status = read_proc_status_kb()
    if "VmRSS" in status:
        return round(status["VmRSS"] / 1024.0, 2)
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)


def read_peak_rss_mb() -> float:
    """Return process high-water mark RSS in MiB."""
    status = read_proc_status_kb()
    ru_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_kb = max(status.get("VmHWM", 0), status.get("VmRSS", 0), ru_kb)
    return round(peak_kb / 1024.0, 2)


def read_proc_io_write_bytes() -> int | None:
    """Return cumulative storage write_bytes from /proc/self/io when readable."""
    io_path = Path("/proc/self/io")
    if not io_path.exists():
        return None
    try:
        for line in io_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("write_bytes:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1])
    except OSError:
        return None
    return None


def synthesise_three_page_bill_pdf() -> bytes:
    """Generate a synthetic 3-page Australian utility invoice PDF in memory."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)

    pages = [
        [
            "ORIGIN ENERGY RETAIL PTY LTD - TAX INVOICE",
            "ABN 22 078 868 425 | Account Number: 4001928374",
            "Supply Address: 42 Maple Street, Brisbane QLD 4000",
            "Issue Date: 15 Apr 2026 | Due Date: 06 May 2026",
            "Billing Period: 14 Jan 2026 to 13 Apr 2026 (90 days)",
            "Previous Balance: $0.00 | Payments Received: $0.00",
            "New Charges: $429.00 (includes GST of $39.00)",
            "Total Amount Due: $429.00 AUD",
            "BPAY Biller Code: 14639 | Ref: 100482910492",
        ],
        [
            "PAGE 2 - ELECTRICITY USAGE & METER READINGS",
            "NMI: 30019283741 | Meter Read Type: ACTUAL",
            "General Usage Peak: 680.0 kWh @ $0.3400/kWh = $231.20",
            "Controlled Load Off-Peak: 410.0 kWh @ $0.2100/kWh = $86.10",
            "Daily Supply Charge: 90 days @ $1.2411/day = $111.70",
            "Total New Charges Before Credits: $429.00",
            "Average Daily Usage: 12.11 kWh/day",
        ],
        [
            "PAGE 3 - PAYMENT OPTIONS & IMPORTANT INFORMATION",
            "Pay via BPAY, Osko PayID, or Electronic Funds Transfer.",
            "Please include your customer reference number with every payment.",
            "Energy Ombudsman Queensland: 1800 662 837 (free call).",
            "Concessions and hardship support are available upon request.",
            "Thank you for choosing Origin Energy Australia.",
        ],
    ]

    for lines in pages:
        c.setFont("Helvetica", 12)
        y = 780
        for line in lines:
            c.drawString(50, y, line)
            y -= 24
        c.showPage()
    c.save()
    return buf.getvalue()


def _run_idle_worker() -> dict[str, Any]:
    """Subprocess entrypoint measuring clean standalone idle RSS after /api/health."""
    from fastapi.testclient import TestClient

    from sharehouse.api.app import build_shared_runtime, create_portal_app
    from sharehouse.config import RuntimeOptions

    with tempfile.TemporaryDirectory(prefix="sh-bench-idle-") as tmp:
        tmp_path = Path(tmp)
        data_dir = tmp_path / "data"
        opts = RuntimeOptions(
            standalone_mode=True,
            data_dir=data_dir,
            database_url=f"sqlite:///{data_dir / 'sharehouse.db'}",
            vault_db_path=data_dir / "vault.db",
            master_key_path=data_dir / ".master.key",
            attachments_dir=data_dir / "attachments",
            backup_dir=data_dir / "backup",
            bank_imports_dir=tmp_path / "share" / "bank_imports",
            vendor_templates_dir=tmp_path / "config" / "vendor_templates",
            static_dir=tmp_path / "static",
            mqtt_discovery_enabled=False,
        )
        t0 = time.perf_counter()
        registry, auth_cache, rate_limiter = build_shared_runtime(opts)
        portal_app = create_portal_app(
            options=opts,
            registry=registry,
            auth_cache=auth_cache,
            rate_limiter=rate_limiter,
        )
        try:
            with TestClient(portal_app) as client:
                resp = client.get("/api/health")
                if resp.status_code != 200 or resp.json().get("status") != "ok":
                    raise RuntimeError(f"Unexpected /api/health response: {resp.status_code}")
                boot_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                gc.collect()
                idle_rss_mb = read_current_rss_mb()
                idle_hwm_mb = read_peak_rss_mb()
        finally:
            registry.db.close()
            registry.vault.checkpoint_truncate()

    return {
        "boot_ms": boot_ms,
        "idle_rss_mb": idle_rss_mb,
        "idle_hwm_mb": idle_hwm_mb,
    }


def _select_tesseract_lang(requested: str | None = None) -> str:
    """Return requested Tesseract language, or prefer 'eng' with installed fallback."""
    if requested:
        return requested
    import pytesseract

    available = [str(lang) for lang in pytesseract.get_languages(config="") if lang != "osd"]
    if "eng" in available:
        return "eng"
    if available:
        return sorted(available)[0]
    return "eng"


def _read_pid_rss_kb(pid: int) -> int:
    """Return VmRSS in KiB for a specific Linux PID, or 0 if it already exited."""
    try:
        text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    except OSError:
        return 0
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    return 0


def _list_child_pids(parent_pid: int) -> list[int]:
    """Return direct child PIDs of parent_pid from Linux /proc/<pid>/task/*/children."""
    children: set[int] = set()
    task_dir = Path(f"/proc/{parent_pid}/task")
    if not task_dir.is_dir():
        return []
    for entry in task_dir.iterdir():
        children_file = entry / "children"
        try:
            raw = children_file.read_text(encoding="utf-8")
        except OSError:
            continue
        for tok in raw.split():
            if tok.isdigit():
                children.add(int(tok))
    return sorted(children)


def _sample_process_tree_rss_kb(parent_pid: int) -> tuple[int, int]:
    """Return (parent_rss_kb, post_exec_children_rss_kb) avoiding fork() CoW double-counting."""
    parent_rss = _read_pid_rss_kb(parent_pid)
    try:
        parent_comm = Path(f"/proc/{parent_pid}/comm").read_text(encoding="utf-8").strip()
    except OSError:
        parent_comm = "python"

    children_rss = 0
    for cpid in _list_child_pids(parent_pid):
        try:
            child_comm = Path(f"/proc/{cpid}/comm").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        # Ignore pre-exec fork() clones that still share parent CoW pages
        if child_comm == parent_comm:
            continue
        children_rss += _read_pid_rss_kb(cpid)
    return parent_rss, children_rss


def _run_ocr_worker(host_ram_mb: int, ocr_lang: str | None = None) -> dict[str, Any]:
    """Subprocess entrypoint measuring isolated 3-page Tesseract OCR peak RSS."""
    import threading

    os.environ["OMP_THREAD_LIMIT"] = "1"
    from sharehouse.config import RuntimeOptions
    from sharehouse.ingestion.ocr_worker import run_serialized_ocr

    resolved_lang = _select_tesseract_lang(ocr_lang)
    my_pid = os.getpid()
    stop_sampler = threading.Event()
    peak_samples = {"parent_kb": 0, "child_kb": 0, "combined_kb": 0}

    def _sampler() -> None:
        while not stop_sampler.is_set():
            p_kb, c_kb = _sample_process_tree_rss_kb(my_pid)
            if p_kb > peak_samples["parent_kb"]:
                peak_samples["parent_kb"] = p_kb
            if c_kb > peak_samples["child_kb"]:
                peak_samples["child_kb"] = c_kb
            if p_kb + c_kb > peak_samples["combined_kb"]:
                peak_samples["combined_kb"] = p_kb + c_kb
            stop_sampler.wait(0.01)

    with tempfile.TemporaryDirectory(prefix="sh-bench-ocr-") as tmp:
        data_dir = Path(tmp) / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        before_files = set(data_dir.rglob("*"))

        pdf_bytes = synthesise_three_page_bill_pdf()
        opts = RuntimeOptions(
            standalone_mode=True,
            data_dir=data_dir,
            ocr_engine="tesseract",
            ocr_max_dpi=300,
        )

        sampler_thread = threading.Thread(target=_sampler, daemon=True)
        sampler_thread.start()
        try:
            t0 = time.perf_counter()
            result = asyncio.run(
                run_serialized_ocr(
                    pdf_bytes,
                    is_pdf=True,
                    semaphore=asyncio.Semaphore(1),
                    options=opts,
                    max_pages=3,
                    host_ram_mb=host_ram_mb,
                    lang=resolved_lang,
                )
            )
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        finally:
            stop_sampler.set()
            sampler_thread.join(timeout=1.0)

        after_files = set(data_dir.rglob("*"))
        data_dir_scratch_files = len(after_files - before_files)
        python_peak_rss_mb = round(
            max(read_peak_rss_mb(), peak_samples["parent_kb"] / 1024.0),
            2,
        )
        child_peak_rss_mb = round(peak_samples["child_kb"] / 1024.0, 2)
        combined_peak_rss_mb = round(
            max(python_peak_rss_mb, peak_samples["combined_kb"] / 1024.0),
            2,
        )
        gc.collect()
        python_post_rss_mb = read_current_rss_mb()

    return {
        "duration_ms": duration_ms,
        "pages_processed": result.pages_processed,
        "total_pages": result.total_pages,
        "engine_used": result.engine_used,
        "lang_used": resolved_lang,
        "dpi_used": result.dpi_used,
        "mean_confidence": result.mean_confidence,
        "extracted_chars": len(result.text),
        "python_peak_rss_mb": python_peak_rss_mb,
        "python_post_rss_mb": python_post_rss_mb,
        "tesseract_child_peak_rss_mb": child_peak_rss_mb,
        "combined_peak_rss_mb": combined_peak_rss_mb,
        "data_dir_scratch_files": data_dir_scratch_files,
    }


def _invoke_internal_worker(
    worker_name: str, extra_args: list[str] | None = None
) -> dict[str, Any]:
    env = dict(os.environ)
    env["OMP_THREAD_LIMIT"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = [sys.executable, str(Path(__file__).resolve()), f"--internal-worker={worker_name}"]
    if extra_args:
        cmd.extend(extra_args)
    proc = subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Benchmark worker {worker_name!r} failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError(f"Benchmark worker {worker_name!r} emitted no JSON output")
    return dict(json.loads(lines[-1]))


def measure_idle_rss(limit_mb: float) -> dict[str, Any]:
    """Measure clean standalone ShareHouse idle RSS in an isolated subprocess."""
    metrics = _invoke_internal_worker("idle")
    metrics["limit_mb"] = limit_mb
    metrics["passed"] = float(metrics["idle_rss_mb"]) <= limit_mb
    return metrics


def measure_ocr_peak_rss(
    host_ram_mb: int,
    limit_mb: float,
    *,
    ocr_lang: str | None = None,
) -> dict[str, Any]:
    """Measure 3-page Tesseract 5 OCR peak RSS in an isolated subprocess."""
    if shutil.which("tesseract") is None:
        return {
            "skipped": True,
            "reason": "tesseract binary not found on PATH",
            "limit_mb": limit_mb,
            "passed": False,
        }
    extra = [f"--host-ram-mb={host_ram_mb}"]
    if ocr_lang:
        extra.append(f"--ocr-lang={ocr_lang}")
    metrics = _invoke_internal_worker("ocr", extra)
    metrics["limit_mb"] = limit_mb
    metrics["passed"] = (
        int(metrics["pages_processed"]) == 3
        and int(metrics["data_dir_scratch_files"]) == 0
        and float(metrics["combined_peak_rss_mb"]) <= limit_mb
    )
    return metrics


def measure_reportlab_pdf_latency(runs: int, limit_ms: float) -> dict[str, Any]:
    """Measure ShareHouse ReportLab settlement PDF latency (cold + warm iterations)."""
    from sharehouse.ledger.settlement_pdf import PdfRenderer

    sample_settlement = {
        "resident_id": "res_benchmark_01",
        "full_name": "Alex Housemate",
        "currency": "AUD",
        "move_out_date": "2026-06-30",
        "bond_custodian": "statutory_authority",
        "osko_settlement_memo": "SH-2026-06-SETTLE",
        "settlement_mode": "final_clean_break",
        "open_receivable_cents": 18500,
        "prorated_final_rent_cents": 45000,
        "prepaid_rent_refund_cents": 30000,
        "accrued_utility_cents": 9250,
        "holdback_buffer_cents": 10000,
        "bond_held_cents": 120000,
        "bond_deductions_cents": 0,
        "cash_bond_refund_cents": 0,
        "kitty_refund_cents": 4500,
        "net_cash_to_resident_cents": -38250,
    }

    renderer = PdfRenderer(asyncio.Semaphore(1))

    async def _run_batch() -> tuple[float, list[float], int]:
        t_cold = time.perf_counter()
        cold_pdf = await renderer.render_settlement_pdf(sample_settlement)
        cold_ms = (time.perf_counter() - t_cold) * 1000.0
        if not cold_pdf.startswith(b"%PDF-"):
            raise RuntimeError("ReportLab did not emit a valid PDF header")

        timings_ms: list[float] = []
        last_size = len(cold_pdf)
        for _ in range(max(1, runs)):
            t0 = time.perf_counter()
            pdf_bytes = await renderer.render_settlement_pdf(sample_settlement)
            timings_ms.append((time.perf_counter() - t0) * 1000.0)
            last_size = len(pdf_bytes)
        return cold_ms, timings_ms, last_size

    cold_ms, warm_ms, pdf_bytes_len = asyncio.run(_run_batch())
    sorted_warm = sorted(warm_ms)
    p95_idx = min(len(sorted_warm) - 1, math.ceil(0.95 * len(sorted_warm)) - 1)
    median_ms = statistics.median(sorted_warm)
    p95_ms = sorted_warm[p95_idx]
    max_ms = sorted_warm[-1]

    return {
        "runs": len(warm_ms),
        "cold_ms": round(cold_ms, 2),
        "median_ms": round(median_ms, 2),
        "p95_ms": round(p95_ms, 2),
        "max_ms": round(max_ms, 2),
        "pdf_bytes": pdf_bytes_len,
        "limit_ms": limit_ms,
        "passed": median_ms < limit_ms and max_ms < limit_ms,
    }


def measure_sqlite_write_stats(
    writes: int,
    checkpoint_limit_ms: float,
) -> dict[str, Any]:
    """Measure SQLite WAL write throughput, checkpoint truncation, and HMAC audit integrity."""
    from sharehouse.db.engine import DatabaseManager, begin_immediate
    from sharehouse.security.audit import AuditLogger
    from sharehouse.security.vault import SecretVault

    with tempfile.TemporaryDirectory(prefix="sh-bench-sqlite-") as tmp:
        data_dir = Path(tmp) / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        db_path = data_dir / "sharehouse.db"
        vault_path = data_dir / "vault.db"
        key_path = data_dir / ".master.key"

        db = DatabaseManager(f"sqlite:///{db_path}")
        db.bootstrap_schema()
        vault = SecretVault(vault_db_path=vault_path, master_key_path=key_path)
        vault.initialize()
        audit = AuditLogger(vault)

        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with db.raw_connection() as conn, begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO house_settings (house_id, house_name, created_at, updated_at)
                VALUES ('default', 'Benchmark House', ?, ?);
                """,
                (now_iso, now_iso),
            )
            conn.execute(
                """
                INSERT INTO residents (
                    id, house_id, display_name, full_name, role, is_active, created_at, updated_at
                ) VALUES ('res_bench', 'default', 'Bench', 'Bench Admin', 'admin', 1, ?, ?);
                """,
                (now_iso, now_iso),
            )

        io_before = read_proc_io_write_bytes()
        wal_path = Path(f"{db_path}-wal")
        t0 = time.perf_counter()
        with db.raw_connection() as conn:
            for idx in range(writes):
                with begin_immediate(conn):
                    bill_id = f"bill_bench_{idx:05d}"
                    conn.execute(
                        """
                        INSERT INTO bills (
                            id, house_id, vendor_name, category, currency,
                            issue_date, due_date, period_start, period_end,
                            new_charges_cents, previous_balance_cents, payments_received_cents,
                            adjustments_credits_cents, tax_cents, total_amount_due_cents,
                            extraction_tier, confidence_score, validation_status, status,
                            created_at, updated_at
                        ) VALUES (
                            ?, 'default', 'Origin Energy', 'electricity', 'AUD',
                            '2026-04-15', '2026-05-06', '2026-01-14', '2026-04-13',
                            12000, 0, 0, 0, 1091, 12000,
                            'template', 0.99, 'PASS', 'NEEDS_REVIEW',
                            ?, ?
                        );
                        """,
                        (bill_id, now_iso, now_iso),
                    )
                    audit.log_event(
                        conn,
                        actor_ha_user_id=None,
                        actor_resident_id="res_bench",
                        actor_display_name="Bench",
                        auth_channel="external_portal",
                        action="bill.ingested",
                        entity_type="bill",
                        entity_id=bill_id,
                        diff={"seq": idx, "amount_cents": 12000},
                        in_existing_transaction=True,
                    )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            # Sample WAL size while the connection is still open (before close auto-checkpoint)
            wal_before_bytes = wal_path.stat().st_size if wal_path.exists() else 0
        io_after = read_proc_io_write_bytes()

        t_ckpt = time.perf_counter()
        db.checkpoint_truncate()
        vault.checkpoint_truncate()
        checkpoint_ms = (time.perf_counter() - t_ckpt) * 1000.0

        wal_after_bytes = wal_path.stat().st_size if wal_path.exists() else 0
        db_size_bytes = db_path.stat().st_size if db_path.exists() else 0
        integrity = db.integrity_check()
        fk_violations = len(db.foreign_key_check())
        with db.raw_connection() as conn:
            chain = audit.verify_chain(conn)

        db.close()

    writes_per_sec = round((writes / elapsed_ms) * 1000.0, 1) if elapsed_ms > 0 else 0.0
    io_delta_bytes = (
        max(0, io_after - io_before) if (io_before is not None and io_after is not None) else None
    )

    passed = (
        integrity == "ok"
        and fk_violations == 0
        and chain.valid
        and chain.checked_rows == writes
        and wal_after_bytes == 0
        and checkpoint_ms < checkpoint_limit_ms
    )
    return {
        "writes_count": writes,
        "elapsed_ms": round(elapsed_ms, 2),
        "writes_per_sec": writes_per_sec,
        "db_size_bytes": db_size_bytes,
        "wal_size_before_checkpoint_bytes": wal_before_bytes,
        "wal_size_after_checkpoint_bytes": wal_after_bytes,
        "checkpoint_truncate_ms": round(checkpoint_ms, 2),
        "checkpoint_limit_ms": checkpoint_limit_ms,
        "integrity_check": integrity,
        "foreign_key_violations": fk_violations,
        "audit_chain_valid": chain.valid,
        "audit_rows_verified": chain.checked_rows,
        "proc_io_write_bytes_delta": io_delta_bytes,
        "passed": passed,
    }


def run_optional_soak(duration_seconds: float, drift_limit_mb: float) -> dict[str, Any]:
    """Run an optional sustained RSS-drift soak loop exercising SQLite & PDF generation."""
    from sharehouse.ledger.settlement_pdf import PdfRenderer

    renderer = PdfRenderer(asyncio.Semaphore(1))
    sample = {
        "resident_id": "res_soak",
        "full_name": "Soak Resident",
        "currency": "AUD",
        "move_out_date": "2026-06-30",
        "bond_custodian": "statutory_authority",
        "osko_settlement_memo": "SH-SOAK",
        "settlement_mode": "final_clean_break",
        "net_cash_to_resident_cents": 0,
    }

    gc.collect()
    rss_start = read_current_rss_mb()
    samples: list[float] = [rss_start]
    deadline = time.monotonic() + duration_seconds
    iterations = 0
    while time.monotonic() < deadline:
        asyncio.run(renderer.render_settlement_pdf(sample))
        iterations += 1
        gc.collect()
        samples.append(read_current_rss_mb())
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.5, remaining))

    rss_end = samples[-1]
    rss_drift = round(rss_end - rss_start, 2)
    return {
        "duration_seconds": duration_seconds,
        "iterations": iterations,
        "rss_start_mb": rss_start,
        "rss_end_mb": rss_end,
        "rss_max_mb": max(samples),
        "rss_drift_mb": rss_drift,
        "drift_limit_mb": drift_limit_mb,
        "passed": rss_drift <= drift_limit_mb,
    }


def run_benchmark_suite(
    *,
    profile: HardwareProfile,
    pdf_runs: int = 5,
    sqlite_writes: int = 200,
    soak_seconds: float = 0.0,
    ocr_lang: str | None = None,
) -> dict[str, Any]:
    """Execute the full hardware validation benchmark suite and return a structured report."""
    idle = measure_idle_rss(profile.idle_rss_limit_mb)
    ocr = measure_ocr_peak_rss(
        profile.host_ram_mb,
        profile.ocr_peak_rss_limit_mb,
        ocr_lang=ocr_lang,
    )
    pdf = measure_reportlab_pdf_latency(pdf_runs, profile.pdf_latency_limit_ms)
    sqlite_stats = measure_sqlite_write_stats(sqlite_writes, profile.checkpoint_limit_ms)

    results: dict[str, Any] = {
        "timestamp_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "profile": asdict(profile),
        "idle_rss": idle,
        "ocr_3page_tesseract": ocr,
        "reportlab_pdf": pdf,
        "sqlite_wal": sqlite_stats,
    }

    checks = [
        bool(idle["passed"]),
        bool(ocr["passed"]),
        bool(pdf["passed"]),
        bool(sqlite_stats["passed"]),
    ]

    if soak_seconds > 0:
        soak = run_optional_soak(soak_seconds, profile.soak_drift_limit_mb)
        results["soak"] = soak
        checks.append(bool(soak["passed"]))

    results["all_passed"] = all(checks)
    return results


def _format_human_report(report: dict[str, Any]) -> str:
    prof = report["profile"]
    idle = report["idle_rss"]
    ocr = report["ocr_3page_tesseract"]
    pdf = report["reportlab_pdf"]
    sq = report["sqlite_wal"]

    lines = [
        f"ShareHouse Hardware Benchmark — {prof['name']} ({prof['description']})",
        "-" * 78,
        (
            f"[{'PASS' if idle['passed'] else 'FAIL'}] Idle RSS: "
            f"{idle['idle_rss_mb']:.2f} MB (HWM {idle['idle_hwm_mb']:.2f} MB, "
            f"boot {idle['boot_ms']:.1f} ms) <= {idle['limit_mb']:.0f} MB"
        ),
    ]
    if ocr.get("skipped"):
        lines.append(f"[FAIL] 3-Page Tesseract OCR: skipped ({ocr.get('reason')})")
    else:
        lines.append(
            f"[{'PASS' if ocr['passed'] else 'FAIL'}] 3-Page Tesseract OCR ({ocr['dpi_used']} DPI): "
            f"combined peak {ocr['combined_peak_rss_mb']:.2f} MB "
            f"(py {ocr['python_peak_rss_mb']:.2f} MB + tesseract {ocr['tesseract_child_peak_rss_mb']:.2f} MB) "
            f"<= {ocr['limit_mb']:.0f} MB in {ocr['duration_ms']:.1f} ms "
            f"(data-dir scratch files: {ocr['data_dir_scratch_files']})"
        )
    lines.append(
        f"[{'PASS' if pdf['passed'] else 'FAIL'}] ReportLab Settlement PDF ({pdf['runs']} runs): "
        f"median {pdf['median_ms']:.2f} ms, p95 {pdf['p95_ms']:.2f} ms, "
        f"max {pdf['max_ms']:.2f} ms (cold {pdf['cold_ms']:.2f} ms, {pdf['pdf_bytes']} B) "
        f"< {pdf['limit_ms']:.0f} ms"
    )
    io_note = (
        f", proc write_bytes={sq['proc_io_write_bytes_delta']} B"
        if sq["proc_io_write_bytes_delta"] is not None
        else ""
    )
    lines.append(
        f"[{'PASS' if sq['passed'] else 'FAIL'}] SQLite WAL ({sq['writes_count']} tx): "
        f"{sq['writes_per_sec']:.1f} tx/s, checkpoint(TRUNCATE) {sq['checkpoint_truncate_ms']:.2f} ms, "
        f"WAL {sq['wal_size_before_checkpoint_bytes']} B -> {sq['wal_size_after_checkpoint_bytes']} B, "
        f"integrity={sq['integrity_check']}, audit_valid={sq['audit_chain_valid']}{io_note}"
    )
    if "soak" in report:
        soak = report["soak"]
        lines.append(
            f"[{'PASS' if soak['passed'] else 'FAIL'}] Soak ({soak['duration_seconds']:.1f}s, "
            f"{soak['iterations']} iters): RSS drift {soak['rss_drift_mb']:+.2f} MB "
            f"(start {soak['rss_start_mb']:.2f} MB -> end {soak['rss_end_mb']:.2f} MB, "
            f"limit <= {soak['drift_limit_mb']:.0f} MB)"
        )
    lines.append("-" * 78)
    lines.append(f"OVERALL: {'PASS' if report['all_passed'] else 'FAIL'}")
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="ShareHouse hardware soak & benchmark tool (HA Green / Raspberry Pi 4).",
    )
    parser.add_argument(
        "--profile",
        choices=sorted(PROFILES.keys()),
        default="ha-green",
        help="Target hardware profile (default: ha-green).",
    )
    parser.add_argument(
        "--idle-limit-mb",
        type=float,
        default=None,
        help="Override idle RSS pass ceiling in MiB (default: 120).",
    )
    parser.add_argument(
        "--ocr-peak-limit-mb",
        type=float,
        default=None,
        help="Override 3-page Tesseract OCR peak RSS ceiling in MiB (default: 300 HA Green / 250 RPi 4).",
    )
    parser.add_argument(
        "--pdf-limit-ms",
        type=float,
        default=None,
        help="Override ReportLab PDF render latency ceiling in ms (default: 300).",
    )
    parser.add_argument(
        "--pdf-runs",
        type=int,
        default=5,
        help="Number of timed warm ReportLab PDF iterations (default: 5).",
    )
    parser.add_argument(
        "--sqlite-writes",
        type=int,
        default=200,
        help="Number of transactional bill+audit SQLite writes to benchmark (default: 200).",
    )
    parser.add_argument(
        "--soak-seconds",
        type=float,
        default=0.0,
        help="Optional sustained soak duration in seconds for RSS drift check (default: 0).",
    )
    parser.add_argument(
        "--ocr-lang",
        default=None,
        help="Tesseract language code (defaults to 'eng' if installed, else first available).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON benchmark report to stdout.",
    )
    # Internal subprocess worker hooks (not part of the public CLI)
    parser.add_argument(
        "--internal-worker", choices=["idle", "ocr"], default=None, help=argparse.SUPPRESS
    )
    parser.add_argument("--host-ram-mb", type=int, default=4096, help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.internal_worker == "idle":
        print(json.dumps(_run_idle_worker()))
        return 0
    if args.internal_worker == "ocr":
        print(json.dumps(_run_ocr_worker(args.host_ram_mb, args.ocr_lang)))
        return 0

    base = PROFILES[args.profile]
    profile = HardwareProfile(
        name=base.name,
        description=base.description,
        host_ram_mb=base.host_ram_mb,
        idle_rss_limit_mb=(
            args.idle_limit_mb if args.idle_limit_mb is not None else base.idle_rss_limit_mb
        ),
        ocr_peak_rss_limit_mb=(
            args.ocr_peak_limit_mb
            if args.ocr_peak_limit_mb is not None
            else base.ocr_peak_rss_limit_mb
        ),
        pdf_latency_limit_ms=(
            args.pdf_limit_ms if args.pdf_limit_ms is not None else base.pdf_latency_limit_ms
        ),
        checkpoint_limit_ms=base.checkpoint_limit_ms,
        soak_drift_limit_mb=base.soak_drift_limit_mb,
    )

    report = run_benchmark_suite(
        profile=profile,
        pdf_runs=args.pdf_runs,
        sqlite_writes=args.sqlite_writes,
        soak_seconds=args.soak_seconds,
        ocr_lang=args.ocr_lang,
    )

    if args.json_output:
        print(json.dumps(report, indent=2))
    else:
        print(_format_human_report(report))

    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
