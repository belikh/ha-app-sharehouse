"""5-part Move-Out Final Settlement calculator and ReportLab (BSD-3-Clause) PDF renderer."""

from __future__ import annotations

import asyncio
import html
import io
import sqlite3
from dataclasses import dataclass
from datetime import date
from typing import Any

from sharehouse.ledger.coa import (
    ACCT_HOUSE_KITTY_CASH,
    ACCT_HOUSE_KITTY_RESERVE,
    ACCT_PREPAID_RENT,
    ACCT_RESIDENT_RECEIVABLES,
    ACCT_SECURITY_BONDS_HELD,
)
from sharehouse.ledger.hamilton import hamilton_allocate


def format_minor_units(amount_cents: int, currency: str = "AUD") -> str:
    """Format integer minor units deterministically without floats."""
    zero_decimal = {"JPY", "KRW", "VND"}
    three_decimal = {"KWD", "BHD", "OMR", "JOD", "TND"}
    sign = "-" if amount_cents < 0 else ""
    mag = abs(amount_cents)
    if currency in zero_decimal:
        return f"{sign}{currency} {mag:,}"
    if currency in three_decimal:
        whole, frac = divmod(mag, 1000)
        return f"{sign}{currency} {whole:,}.{frac:03d}"
    whole, frac = divmod(mag, 100)
    return f"{sign}{currency} {whole:,}.{frac:02d}"


@dataclass(frozen=True)
class SettlementCalculation:
    house_id: str
    resident_id: str
    display_name: str
    full_name: str
    occupancy_id: str
    move_out_date: str
    currency: str
    settlement_mode: str
    bond_custodian: str
    open_receivable_cents: int
    prorated_final_rent_cents: int
    prepaid_rent_refund_cents: int
    accrued_utility_cents: int
    holdback_buffer_cents: int
    kitty_refund_cents: int
    bond_held_cents: int
    bond_deductions_cents: int
    cash_bond_refund_cents: int
    net_cash_to_resident_cents: int
    osko_settlement_memo: str
    estimated_read_warning: bool


def calculate_move_out_settlement(
    conn: sqlite3.Connection,
    *,
    resident_id: str,
    move_out_date: str,
    utility_mode: str = "final_clean_break",
    bond_deductions_cents: int = 0,
    ha_meter_accrued_cents: int | None = None,
) -> SettlementCalculation:
    """Compute the canonical 5-part Move-Out Final Settlement enforcing AU statutory bond guardrails."""
    res_row = conn.execute(
        "SELECT id, house_id, display_name, full_name FROM residents WHERE id = ?;",
        (resident_id,),
    ).fetchone()
    if res_row is None:
        raise ValueError(f"Resident {resident_id!r} not found")

    house_id = str(res_row["house_id"])
    hs_row = conn.execute(
        "SELECT default_currency, kitty_move_out_policy FROM house_settings WHERE house_id = ?;",
        (house_id,),
    ).fetchone()
    currency = str(hs_row["default_currency"]) if hs_row is not None else "AUD"
    kitty_policy = (
        str(hs_row["kitty_move_out_policy"]) if hs_row is not None else "non_refundable_pool"
    )

    occ_row = conn.execute(
        """
        SELECT o.id, o.room_id, o.move_in_date, o.move_out_date, o.bond_amount_cents,
               o.bond_custodian, o.prepaid_rent_cents, rm.base_rent_cents
        FROM occupancies o
        JOIN rooms rm ON rm.id = o.room_id
        WHERE o.resident_id = ?
        ORDER BY o.move_in_date DESC
        LIMIT 1;
        """,
        (resident_id,),
    ).fetchone()
    if occ_row is None:
        raise ValueError(f"No occupancy record found for resident {resident_id!r}")

    occupancy_id = str(occ_row["id"])
    bond_custodian = str(occ_row["bond_custodian"])
    mo_date = date.fromisoformat(move_out_date)
    mi_date = date.fromisoformat(str(occ_row["move_in_date"]))

    # 1. Open posted ledger receivable (1100:<resident_id>)
    rec_row = conn.execute(
        """
        SELECT COALESCE(SUM(ll.debit_cents), 0) - COALESCE(SUM(ll.credit_cents), 0) AS bal
        FROM ledger_lines ll
        JOIN journal_entries je ON je.id = ll.journal_entry_id
        WHERE je.house_id = ? AND je.is_posted = 1
          AND ll.account_code = ? AND ll.resident_id = ?;
        """,
        (house_id, ACCT_RESIDENT_RECEIVABLES, resident_id),
    ).fetchone()
    open_receivable_cents = int(rec_row["bal"]) if rec_row is not None else 0

    # 2. Prorated final rent & prepaid rent offset (2300:<resident_id>)
    prepaid_row = conn.execute(
        """
        SELECT COALESCE(SUM(ll.credit_cents), 0) - COALESCE(SUM(ll.debit_cents), 0) AS bal
        FROM ledger_lines ll
        JOIN journal_entries je ON je.id = ll.journal_entry_id
        WHERE je.house_id = ? AND je.is_posted = 1
          AND ll.account_code = ? AND ll.resident_id = ?;
        """,
        (house_id, ACCT_PREPAID_RENT, resident_id),
    ).fetchone()
    prepaid_ledger = max(0, int(prepaid_row["bal"]) if prepaid_row is not None else 0)
    prepaid_rent_refund_cents = (
        prepaid_ledger if prepaid_ledger > 0 else int(occ_row["prepaid_rent_cents"])
    )

    prorated_final_rent_cents = 0
    base_rent_cents = occ_row["base_rent_cents"]
    if base_rent_cents is not None and int(base_rent_cents) > 0:
        # Check last posted rent bill period_end for house; prorate unbilled rent days through move_out_date
        last_rent = conn.execute(
            """
            SELECT MAX(period_end) AS last_end
            FROM bills
            WHERE house_id = ? AND category = 'rent'
              AND status IN ('APPROVED', 'PARTIALLY_PAID', 'PAID')
              AND period_end IS NOT NULL;
            """,
            (house_id,),
        ).fetchone()
        if last_rent is not None and last_rent["last_end"] is not None:
            rent_start = date.fromisoformat(str(last_rent["last_end"]))
            if mo_date > rent_start:
                unbilled_days = (mo_date - rent_start).days
                # Integer floor of monthly/weekly rent run-rate (base_rent_cents assumed weekly if <= 30d or monthly / 30)
                prorated_final_rent_cents = (int(base_rent_cents) * unbilled_days) // 7
        elif mo_date >= mi_date:
            # No prior posted rent bill: only prorate if unbilled days explicitly exist after month start
            prorated_final_rent_cents = 0

    # 3. Accrued unbilled utilities across active utility categories
    accrued_utility_cents = 0
    estimated_read_warning = False
    if ha_meter_accrued_cents is not None:
        accrued_utility_cents = max(0, int(ha_meter_accrued_cents))
    else:
        active_res_rows = conn.execute(
            """
            SELECT DISTINCT o.resident_id
            FROM occupancies o
            JOIN residents r ON r.id = o.resident_id
            WHERE o.house_id = ? AND r.role != 'guest'
              AND o.move_in_date <= ?
              AND (o.move_out_date IS NULL OR o.move_out_date >= ?);
            """,
            (house_id, move_out_date, move_out_date),
        ).fetchall()
        active_rids = sorted({str(r["resident_id"]) for r in active_res_rows} | {resident_id})

        for cat in ("electricity", "gas", "water", "internet"):
            cat_bills = conn.execute(
                """
                SELECT period_start, period_end,
                       COALESCE(base_splittable_principal_cents,
                                new_charges_cents + adjustments_credits_cents - personal_excluded_cents) AS principal_cents,
                       meter_read_type
                FROM bills
                WHERE house_id = ? AND category = ?
                  AND status IN ('APPROVED', 'PARTIALLY_PAID', 'PAID')
                  AND period_start IS NOT NULL AND period_end IS NOT NULL
                ORDER BY period_end DESC
                LIMIT 4;
                """,
                (house_id, cat),
            ).fetchall()
            if not cat_bills:
                continue
            latest_end = date.fromisoformat(str(cat_bills[0]["period_end"]))
            if str(cat_bills[0]["meter_read_type"]) == "estimated":
                estimated_read_warning = True
            if mo_date <= latest_end:
                continue
            elapsed_days = (mo_date - latest_end).days
            sum_principal = 0
            sum_days = 0
            for b in cat_bills:
                ps = date.fromisoformat(str(b["period_start"]))
                pe = date.fromisoformat(str(b["period_end"]))
                pdays = max(1, (pe - ps).days + 1)
                sum_principal += max(0, int(b["principal_cents"]))
                sum_days += pdays
            if sum_days > 0 and sum_principal > 0:
                house_accrued = (sum_principal * elapsed_days) // sum_days
                if house_accrued > 0 and active_rids:
                    weights = {rid: 1 for rid in active_rids}
                    shares, _ = hamilton_allocate(house_accrued, weights, {})
                    accrued_utility_cents += max(0, shares.get(resident_id, 0))

    holdback_buffer_cents = (
        (accrued_utility_cents // 10)
        if (utility_mode == "holdback_and_trueup" and accrued_utility_cents > 0)
        else 0
    )

    # 4. Ring-fenced Security Bond (2200:<resident_id>) + AU statutory authority guardrail
    bond_row = conn.execute(
        """
        SELECT COALESCE(SUM(ll.credit_cents), 0) - COALESCE(SUM(ll.debit_cents), 0) AS bal
        FROM ledger_lines ll
        JOIN journal_entries je ON je.id = ll.journal_entry_id
        WHERE je.house_id = ? AND je.is_posted = 1
          AND ll.account_code = ? AND ll.resident_id = ?;
        """,
        (house_id, ACCT_SECURITY_BONDS_HELD, resident_id),
    ).fetchone()
    bond_ledger = max(0, int(bond_row["bal"]) if bond_row is not None else 0)
    bond_held_cents = bond_ledger if bond_ledger > 0 else int(occ_row["bond_amount_cents"])

    if bond_custodian == "statutory_authority":
        effective_bond_deductions = 0
        cash_bond_refund_cents = 0
    else:
        effective_bond_deductions = min(bond_held_cents, max(0, bond_deductions_cents))
        cash_bond_refund_cents = max(0, bond_held_cents - effective_bond_deductions)

    # 5. House Kitty refund policy
    kitty_refund_cents = 0
    if kitty_policy == "pro_rata_refund":
        kitty_res_row = conn.execute(
            """
            SELECT COALESCE(SUM(ll.credit_cents), 0) - COALESCE(SUM(ll.debit_cents), 0) AS bal
            FROM ledger_lines ll
            JOIN journal_entries je ON je.id = ll.journal_entry_id
            WHERE je.house_id = ? AND je.is_posted = 1 AND ll.account_code = ?;
            """,
            (house_id, ACCT_HOUSE_KITTY_RESERVE),
        ).fetchone()
        kitty_cash_row = conn.execute(
            """
            SELECT COALESCE(SUM(ll.debit_cents), 0) - COALESCE(SUM(ll.credit_cents), 0) AS bal
            FROM ledger_lines ll
            JOIN journal_entries je ON je.id = ll.journal_entry_id
            WHERE je.house_id = ? AND je.is_posted = 1 AND ll.account_code = ?;
            """,
            (house_id, ACCT_HOUSE_KITTY_CASH),
        ).fetchone()
        kitty_bal = max(
            0,
            int(kitty_res_row["bal"])
            if kitty_res_row and int(kitty_res_row["bal"]) > 0
            else (int(kitty_cash_row["bal"]) if kitty_cash_row else 0),
        )
        cnt_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM residents WHERE house_id = ? AND is_active = 1 AND role IN ('admin', 'member');",
            (house_id,),
        ).fetchone()
        n_members = max(1, int(cnt_row["cnt"]) if cnt_row else 1)
        kitty_refund_cents = kitty_bal // n_members

    net_cash_to_resident_cents = (
        cash_bond_refund_cents
        + prepaid_rent_refund_cents
        + kitty_refund_cents
        - open_receivable_cents
        - prorated_final_rent_cents
        - accrued_utility_cents
        - holdback_buffer_cents
    )

    res_code = str(res_row["display_name"]).upper().replace(" ", "")[:6] or resident_id.upper()[:6]
    osko_memo = f"SH-SETTLE-{res_code}-{move_out_date.replace('-', '')}"

    return SettlementCalculation(
        house_id=house_id,
        resident_id=resident_id,
        display_name=str(res_row["display_name"]),
        full_name=str(res_row["full_name"]),
        occupancy_id=occupancy_id,
        move_out_date=move_out_date,
        currency=currency,
        settlement_mode=utility_mode,
        bond_custodian=bond_custodian,
        open_receivable_cents=open_receivable_cents,
        prorated_final_rent_cents=prorated_final_rent_cents,
        prepaid_rent_refund_cents=prepaid_rent_refund_cents,
        accrued_utility_cents=accrued_utility_cents,
        holdback_buffer_cents=holdback_buffer_cents,
        kitty_refund_cents=kitty_refund_cents,
        bond_held_cents=bond_held_cents,
        bond_deductions_cents=effective_bond_deductions,
        cash_bond_refund_cents=cash_bond_refund_cents,
        net_cash_to_resident_cents=net_cash_to_resident_cents,
        osko_settlement_memo=osko_memo,
        estimated_read_warning=estimated_read_warning,
    )


def render_settlement_html(settlement_data: dict[str, Any]) -> str:
    """Render print-ready HTML Move-Out Settlement Statement."""
    currency = str(settlement_data.get("currency", "AUD"))
    name = html.escape(
        str(settlement_data.get("full_name") or settlement_data.get("resident_id", ""))
    )
    mo_date = html.escape(str(settlement_data.get("move_out_date", "")))
    custodian = html.escape(str(settlement_data.get("bond_custodian", "statutory_authority")))
    osko = html.escape(str(settlement_data.get("osko_settlement_memo", "")))
    net = int(settlement_data.get("net_cash_to_resident_cents", 0))
    net_label = (
        "House Pays Outgoing Resident" if net >= 0 else "Outgoing Resident Transfers to House"
    )

    rows_html = "".join(
        f"<tr><td>{html.escape(label)}</td><td style='text-align:right'>{html.escape(format_minor_units(int(val), currency))}</td></tr>"
        for label, val in (
            ("Open Ledger Receivable (1100)", settlement_data.get("open_receivable_cents", 0)),
            ("Prorated Final Rent", settlement_data.get("prorated_final_rent_cents", 0)),
            ("Prepaid Rent Refund (2300)", settlement_data.get("prepaid_rent_refund_cents", 0)),
            ("Accrued Unbilled Utilities", settlement_data.get("accrued_utility_cents", 0)),
            ("Holdback Buffer (2400)", settlement_data.get("holdback_buffer_cents", 0)),
            ("House Kitty Refund", settlement_data.get("kitty_refund_cents", 0)),
            (
                "Bond Held (2200, informational if statutory)",
                settlement_data.get("bond_held_cents", 0),
            ),
            ("Bond Deductions", settlement_data.get("bond_deductions_cents", 0)),
            ("Cash Bond Refund Included in Net", settlement_data.get("cash_bond_refund_cents", 0)),
        )
    )
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<title>ShareHouse Move-Out Settlement</title></head><body>"
        f"<h1>Move-Out Final Settlement — {name}</h1>"
        f"<p>Move-out date: {mo_date} | Bond custodian: {custodian} | Osko Memo: <code>{osko}</code></p>"
        f"<table><tbody>{rows_html}</tbody>"
        f"<tfoot><tr><th>{net_label}</th><th style='text-align:right'>{html.escape(format_minor_units(abs(net), currency))}</th></tr></tfoot>"
        "</table></body></html>"
    )


def _build_settlement_pdf_sync(settlement_data: dict[str, Any]) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title="ShareHouse Move-Out Final Settlement",
    )
    styles = getSampleStyleSheet()
    currency = str(settlement_data.get("currency", "AUD"))
    name = str(settlement_data.get("full_name") or settlement_data.get("resident_id", "Resident"))
    mo_date = str(settlement_data.get("move_out_date", ""))
    custodian = str(settlement_data.get("bond_custodian", "statutory_authority"))
    osko_memo = str(settlement_data.get("osko_settlement_memo", ""))
    mode = str(settlement_data.get("settlement_mode", "final_clean_break"))
    net_cents = int(settlement_data.get("net_cash_to_resident_cents", 0))

    elements: list[Any] = [
        Paragraph("ShareHouse — Move-Out Final Settlement Statement", styles["Title"]),
        Spacer(1, 4 * mm),
        Paragraph(
            f"<b>Resident:</b> {html.escape(name)} &nbsp;&nbsp; "
            f"<b>Move-Out Date:</b> {html.escape(mo_date)} &nbsp;&nbsp; "
            f"<b>Utility Mode:</b> {html.escape(mode)}",
            styles["Normal"],
        ),
        Paragraph(
            f"<b>Bond Custodian:</b> {html.escape(custodian)} &nbsp;&nbsp; "
            f"<b>Osko Memo:</b> {html.escape(osko_memo)}",
            styles["Normal"],
        ),
        Spacer(1, 5 * mm),
    ]

    table_rows: list[list[str]] = [
        ["Settlement Component", "Amount"],
        [
            "1. Open Ledger Receivable (1100)",
            format_minor_units(int(settlement_data.get("open_receivable_cents", 0)), currency),
        ],
        [
            "2a. Prorated Final Rent Charge",
            format_minor_units(int(settlement_data.get("prorated_final_rent_cents", 0)), currency),
        ],
        [
            "2b. Prepaid Rent Refund (2300)",
            format_minor_units(int(settlement_data.get("prepaid_rent_refund_cents", 0)), currency),
        ],
        [
            "3a. Accrued Unbilled Utilities",
            format_minor_units(int(settlement_data.get("accrued_utility_cents", 0)), currency),
        ],
        [
            "3b. Utility True-Up Holdback (2400)",
            format_minor_units(int(settlement_data.get("holdback_buffer_cents", 0)), currency),
        ],
        [
            "4a. Security Bond Held (2200)",
            format_minor_units(int(settlement_data.get("bond_held_cents", 0)), currency),
        ],
        [
            "4b. Bond Deductions",
            format_minor_units(int(settlement_data.get("bond_deductions_cents", 0)), currency),
        ],
        [
            "4c. Cash Bond Refund (0 if statutory authority)",
            format_minor_units(int(settlement_data.get("cash_bond_refund_cents", 0)), currency),
        ],
        [
            "5. House Kitty Refund",
            format_minor_units(int(settlement_data.get("kitty_refund_cents", 0)), currency),
        ],
        [
            "Net Cash Transfer (+ to Resident / - to House)",
            format_minor_units(net_cents, currency),
        ],
    ]

    tbl = Table(table_rows, colWidths=[115 * mm, 55 * mm])
    tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e293b")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#f1f5f9")),
                ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    elements.append(tbl)

    if custodian == "statutory_authority":
        elements.append(Spacer(1, 5 * mm))
        elements.append(
            Paragraph(
                "<b>Statutory Bond Notice:</b> Security bond is lodged with a statutory authority "
                "(e.g. RBO / RTBA / RTA) and released via statutory co-tenant transfer form. "
                "Cash bond refund in the house net transfer is strictly $0.00.",
                styles["Normal"],
            )
        )

    doc.build(elements)
    return buf.getvalue()


def _build_maintenance_pdf_sync(ticket_data: dict[str, Any]) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, title="ShareHouse Maintenance Escalation Packet")
    styles = getSampleStyleSheet()
    elements: list[Any] = [
        Paragraph("ShareHouse — Maintenance Escalation Packet", styles["Title"]),
        Spacer(1, 4 * mm),
        Paragraph(
            f"<b>Ticket:</b> {html.escape(str(ticket_data.get('title', 'Maintenance Issue')))} "
            f"({html.escape(str(ticket_data.get('severity', 'normal')))})",
            styles["Normal"],
        ),
        Paragraph(
            f"<b>Location:</b> {html.escape(str(ticket_data.get('location', '')))} &nbsp;&nbsp; "
            f"<b>Category:</b> {html.escape(str(ticket_data.get('category', 'other')))}",
            styles["Normal"],
        ),
        Spacer(1, 4 * mm),
        Paragraph(html.escape(str(ticket_data.get("description", ""))), styles["Normal"]),
    ]
    timeline = ticket_data.get("timeline") or []
    if isinstance(timeline, list) and timeline:
        elements.append(Spacer(1, 4 * mm))
        rows = [["Timestamp", "Event", "Actor"]]
        for entry in timeline:
            if isinstance(entry, dict):
                rows.append(
                    [
                        str(entry.get("timestamp", "")),
                        str(entry.get("note", entry.get("status", ""))),
                        str(entry.get("actor", "")),
                    ]
                )
        t = Table(rows, colWidths=[45 * mm, 85 * mm, 40 * mm])
        t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.grey)]))
        elements.append(t)
    doc.build(elements)
    return buf.getvalue()


def _build_onboarding_pdf_sync(pack_data: dict[str, Any]) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, title="ShareHouse Housemate Onboarding Pack")
    styles = getSampleStyleSheet()
    house_name = html.escape(str(pack_data.get("house_name", "ShareHouse")))
    elements: list[Any] = [
        Paragraph(f"{house_name} — Housemate Onboarding Pack", styles["Title"]),
        Spacer(1, 4 * mm),
        Paragraph(
            f"<b>Resident:</b> {html.escape(str(pack_data.get('resident_id', '')))}",
            styles["Normal"],
        ),
        Paragraph(
            f"<b>Osko Payment Memo Prefix:</b> {html.escape(str(pack_data.get('osko_memo_prefix', '')))}",
            styles["Normal"],
        ),
        Paragraph(
            f"<b>House PayID:</b> {html.escape(str(pack_data.get('house_payid_value') or 'Not configured'))}",
            styles["Normal"],
        ),
        Paragraph(
            f"<b>Wi-Fi SSID:</b> {html.escape(str(pack_data.get('wifi_ssid') or 'Not configured'))}",
            styles["Normal"],
        ),
    ]
    doc.build(elements)
    return buf.getvalue()


class PdfRenderer:
    """Implements PdfRendererProtocol using ReportLab (BSD-3-Clause) under Semaphore(1)."""

    def __init__(self, semaphore: asyncio.Semaphore | None = None) -> None:
        self._semaphore = semaphore or asyncio.Semaphore(1)

    async def render_settlement_pdf(self, settlement_data: dict[str, Any]) -> bytes:
        async with self._semaphore:
            return await asyncio.to_thread(_build_settlement_pdf_sync, settlement_data)

    async def render_maintenance_packet_pdf(self, ticket_data: dict[str, Any]) -> bytes:
        async with self._semaphore:
            return await asyncio.to_thread(_build_maintenance_pdf_sync, ticket_data)

    async def render_onboarding_pack_pdf(self, pack_data: dict[str, Any]) -> bytes:
        async with self._semaphore:
            return await asyncio.to_thread(_build_onboarding_pdf_sync, pack_data)
