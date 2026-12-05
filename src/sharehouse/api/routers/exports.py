"""Ledger, personal budget (Actual Budget / Firefly III) & landlord rent-receipt exports."""

from __future__ import annotations

import csv
import io
import sqlite3
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import JSONResponse

from sharehouse.api.deps import (
    ApiError,
    get_db_conn,
    get_service_registry,
    require_admin,
    require_any_resident,
)
from sharehouse.contracts import ServiceRegistry
from sharehouse.security.rbac import (
    CallerIdentity,
    date_range_overlaps_occupancy,
    get_former_tenant_occupancy_windows,
)

router = APIRouter(tags=["Audit"])


def _cents_to_decimal_str(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    abs_c = abs(cents)
    return f"{sign}{abs_c // 100}.{abs_c % 100:02d}"


def _render_simple_pdf_bytes(title: str, lines: list[str]) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    _width, height = A4
    y = height - 50
    c.setFont("Helvetica-Bold", 14)
    c.drawString(45, y, title)
    y -= 24
    c.setFont("Helvetica", 10)
    for ln in lines:
        if y < 50:
            c.showPage()
            y = height - 50
            c.setFont("Helvetica", 10)
        c.drawString(45, y, ln[:110])
        y -= 15
    c.save()
    return buf.getvalue()


@router.get("/api/v1/exports/ledger")
async def export_ledger(
    format: Literal["csv", "json", "pdf"] = Query(default="csv"),
    from_date: str | None = Query(default=None),
    to_date: str | None = Query(default=None),
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> Response:
    if identity.role == "guest":
        raise ApiError(403, "forbidden_role", "Guests cannot export household ledger records")

    clauses = ["je.is_posted = 1"]
    params: list[Any] = []
    if from_date:
        clauses.append("je.effective_date >= ?")
        params.append(from_date)
    if to_date:
        clauses.append("je.effective_date <= ?")
        params.append(to_date)

    where_sql = " AND ".join(clauses)
    je_rows = conn.execute(
        f"""
        SELECT * FROM journal_entries je
        WHERE {where_sql}
        ORDER BY je.effective_date ASC, je.entry_number ASC;
        """,
        tuple(params),
    ).fetchall()

    windows = (
        get_former_tenant_occupancy_windows(conn, identity.resident_id)
        if identity.role == "former_tenant"
        else None
    )

    entries: list[dict[str, Any]] = []
    for je in je_rows:
        eff_d = str(je["effective_date"])
        if windows is not None and not date_range_overlaps_occupancy(windows, eff_d, eff_d):
            continue
        je_id = str(je["id"])
        line_rows = conn.execute(
            "SELECT * FROM ledger_lines WHERE journal_entry_id = ? ORDER BY id ASC;", (je_id,)
        ).fetchall()
        entries.append(
            {
                "id": je_id,
                "entry_number": int(je["entry_number"]),
                "entry_type": str(je["entry_type"]),
                "is_posted": bool(int(je["is_posted"])),
                "reverses_entry_id": je["reverses_entry_id"],
                "bill_id": je["bill_id"],
                "bank_tx_event_id": je["bank_tx_event_id"],
                "currency": str(je["currency"]),
                "effective_date": eff_d,
                "posted_at_utc": str(je["posted_at_utc"]),
                "created_by_ha_user_id": str(je["created_by_ha_user_id"]),
                "memo": str(je["memo"]),
                "lines": [
                    {
                        "id": str(ln["id"]),
                        "account_code": str(ln["account_code"]),
                        "resident_id": ln["resident_id"],
                        "vendor_id": ln["vendor_id"],
                        "bank_account_id": ln["bank_account_id"],
                        "debit_cents": int(ln["debit_cents"]),
                        "credit_cents": int(ln["credit_cents"]),
                        "cent_debt_delta_micro_units": int(ln["cent_debt_delta_micro_units"]),
                        "memo": ln["memo"],
                    }
                    for ln in line_rows
                ],
            }
        )

    if format == "json":
        return JSONResponse(content={"total": len(entries), "items": entries})

    if format == "csv":
        out_buf = io.StringIO()
        writer = csv.writer(out_buf)
        writer.writerow(
            [
                "entry_number",
                "effective_date",
                "entry_type",
                "account_code",
                "resident_id",
                "vendor_id",
                "debit_cents",
                "credit_cents",
                "currency",
                "memo",
            ]
        )
        for je in entries:
            for ln in je["lines"]:
                writer.writerow(
                    [
                        je["entry_number"],
                        je["effective_date"],
                        je["entry_type"],
                        ln["account_code"],
                        ln["resident_id"] or "",
                        ln["vendor_id"] or "",
                        ln["debit_cents"],
                        ln["credit_cents"],
                        je["currency"],
                        ln["memo"] or je["memo"],
                    ]
                )
        return Response(
            content=out_buf.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="sharehouse-ledger.csv"'},
        )

    # PDF export serialized under Semaphore(1)
    pdf_lines = [
        f"Generated: {datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')} | Entries: {len(entries)}",
        "",
    ]
    for je in entries:
        pdf_lines.append(
            f"#{je['entry_number']} {je['effective_date']} [{je['entry_type']}] {je['currency']} - {je['memo']}"
        )
        for ln in je["lines"]:
            pdf_lines.append(
                f"   Acct {ln['account_code']} | Debit: {_cents_to_decimal_str(ln['debit_cents'])} | Credit: {_cents_to_decimal_str(ln['credit_cents'])}"
            )

    async with registry.ocr_pdf_semaphore:
        pdf_bytes = _render_simple_pdf_bytes("ShareHouse Double-Entry Ledger Export", pdf_lines)

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="sharehouse-ledger.pdf"'},
    )


@router.get("/api/v1/exports/personal-budget")
def export_personal_budget(
    target: Literal["actual_budget", "firefly_iii"] = Query(...),
    from_date: str | None = Query(default=None),
    to_date: str | None = Query(default=None),
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> Response:
    """Export strictly the caller's own shared expense shares (zero personal/other-resident leaks)."""
    if identity.role == "guest":
        raise ApiError(403, "forbidden_role", "Guests cannot export personal budget records")

    clauses = [
        "bs.target_type = 'RESIDENT'",
        "bs.resident_id = ?",
        "b.status IN ('APPROVED', 'PARTIALLY_PAID', 'PAID')",
    ]
    params: list[Any] = [identity.resident_id]
    if from_date:
        clauses.append("b.issue_date >= ?")
        params.append(from_date)
    if to_date:
        clauses.append("b.issue_date <= ?")
        params.append(to_date)

    rows = conn.execute(
        f"""
        SELECT b.issue_date, b.vendor_name, b.category, b.currency, b.notes, bs.share_cents
        FROM bill_splits bs
        JOIN bills b ON b.id = bs.bill_id
        WHERE {" AND ".join(clauses)}
        ORDER BY b.issue_date ASC, b.id ASC;
        """,
        tuple(params),
    ).fetchall()

    out_buf = io.StringIO()
    writer = csv.writer(out_buf)
    if target == "actual_budget":
        writer.writerow(["Date", "Payee", "Notes", "Category", "Amount"])
        for r in rows:
            # Expense shares are negative outflows in Actual Budget CSV
            amt_str = _cents_to_decimal_str(-int(r["share_cents"]))
            writer.writerow(
                [
                    str(r["issue_date"]),
                    str(r["vendor_name"]),
                    str(r["notes"] or f"ShareHouse {r['category']}"),
                    str(r["category"]),
                    amt_str,
                ]
            )
    else:
        # firefly_iii format
        writer.writerow(["date", "description", "category", "amount", "currency_code", "type"])
        for r in rows:
            amt_str = _cents_to_decimal_str(int(r["share_cents"]))
            writer.writerow(
                [
                    str(r["issue_date"]),
                    str(r["vendor_name"]),
                    str(r["category"]),
                    amt_str,
                    str(r["currency"]),
                    "withdrawal",
                ]
            )

    return Response(
        content=out_buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="sharehouse-{target}.csv"'},
    )


@router.get("/api/v1/exports/rent-receipts-packet")
async def export_rent_receipts_packet(
    from_date: str | None = Query(default=None),
    to_date: str | None = Query(default=None),
    _identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> Response:
    hs = conn.execute(
        "SELECT house_name, property_address, landlord_name FROM house_settings WHERE house_id = 'default';"
    ).fetchone()
    house_name = str(hs["house_name"]) if hs else "ShareHouse"
    addr = str(hs["property_address"] or "N/A") if hs else "N/A"
    landlord = str(hs["landlord_name"] or "Landlord / Agent") if hs else "Landlord / Agent"

    clauses = ["b.category = 'rent'", "b.status IN ('APPROVED', 'PARTIALLY_PAID', 'PAID')"]
    params: list[Any] = []
    if from_date:
        clauses.append("b.issue_date >= ?")
        params.append(from_date)
    if to_date:
        clauses.append("b.issue_date <= ?")
        params.append(to_date)

    rent_rows = conn.execute(
        f"""
        SELECT b.id, b.issue_date, b.period_start, b.period_end, b.total_amount_due_cents,
               b.currency, b.status, b.vendor_name
        FROM bills b
        WHERE {" AND ".join(clauses)}
        ORDER BY b.issue_date ASC;
        """,
        tuple(params),
    ).fetchall()

    lines = [
        f"Property: {house_name} ({addr})",
        f"Landlord / Agent: {landlord}",
        f"Generated: {datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "",
    ]
    total_cents = 0
    for r in rent_rows:
        amt = int(r["total_amount_due_cents"])
        total_cents += amt
        lines.append(
            f"{r['issue_date']} | {r['period_start'] or '-'}..{r['period_end'] or '-'} | "
            f"{r['vendor_name']} | {r['currency']} {_cents_to_decimal_str(amt)} | {r['status']}"
        )
    lines.append("")
    lines.append(f"Total Rent Bills: {_cents_to_decimal_str(total_cents)}")

    async with registry.ocr_pdf_semaphore:
        pdf_bytes = _render_simple_pdf_bytes("ShareHouse Rent Receipts Summary Packet", lines)

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="sharehouse-rent-receipts-packet.pdf"'
        },
    )
