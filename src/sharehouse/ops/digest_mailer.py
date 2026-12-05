"""Outbound SMTP per-bill & weekly digests (PayID/BSB/BPAY, Osko tag, 7d agenda & PDF)."""

from __future__ import annotations

import asyncio
import json
import logging
import smtplib
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any

from sharehouse.config import RuntimeOptions
from sharehouse.security.vault import SecretVault, VaultLockedError, VaultNotFoundError

logger = logging.getLogger(__name__)

_CAT_OSKO_MAP: dict[str, str] = {
    "electricity": "ELEC",
    "gas": "GAS",
    "water": "WATER",
    "internet": "NET",
    "rent": "RENT",
    "council_rates": "RATES",
    "insurance": "INS",
    "streaming": "STRM",
    "consumables": "CONS",
    "other": "OTHER",
}

EmailSender = Callable[[EmailMessage], Awaitable[None]]


def format_minor_units(cents: int, currency: str = "AUD") -> str:
    sign = "-" if cents < 0 else ""
    abs_c = abs(cents)
    return f"{sign}{currency} {abs_c // 100}.{abs_c % 100:02d}"


def build_osko_memo_tag(issue_date: str, category: str) -> str:
    ym = issue_date[:7] if len(issue_date) >= 7 else datetime.now(UTC).strftime("%Y-%m")
    cat_code = _CAT_OSKO_MAP.get(category, category.upper()[:6])
    return f"SH-{ym}-{cat_code}"


def build_per_bill_digest(
    conn: sqlite3.Connection,
    *,
    bill_id: str,
    resident_id: str,
    options: RuntimeOptions | None = None,
) -> EmailMessage:
    hs = conn.execute("SELECT * FROM house_settings WHERE house_id = 'default';").fetchone()
    house_name = str(hs["house_name"]) if hs else "ShareHouse"
    bill = conn.execute("SELECT * FROM bills WHERE id = ?;", (bill_id,)).fetchone()
    if bill is None:
        raise ValueError(f"Bill {bill_id!r} not found")
    res = conn.execute("SELECT * FROM residents WHERE id = ?;", (resident_id,)).fetchone()
    if res is None:
        raise ValueError(f"Resident {resident_id!r} not found")

    split = conn.execute(
        """
        SELECT * FROM bill_splits
        WHERE bill_id = ? AND resident_id = ? AND target_type = 'RESIDENT'
        LIMIT 1;
        """,
        (bill_id, resident_id),
    ).fetchone()

    currency = str(bill["currency"])
    share_cents = int(split["share_cents"]) if split else 0
    occ_days = int(split["occupied_days"]) if split else 0
    total_days = int(split["total_period_days"]) if split else 0
    cent_delta = int(split["cent_debt_delta_micro_units"]) if split else 0
    due_label = str(bill["due_date"] or bill["issue_date"])
    osko_tag = build_osko_memo_tag(str(bill["issue_date"]), str(bill["category"]))

    msg = EmailMessage()
    msg["Subject"] = (
        f"[ShareHouse · {house_name}] {bill['vendor_name']} Bill Approved — "
        f"Your Share: {format_minor_units(share_cents, currency)} (Due {due_label})"
    )
    msg["From"] = f"{house_name} <noreply@sharehouse.local>"
    msg["To"] = str(res["email"] or f"{resident_id}@sharehouse.local")

    lines: list[str] = [
        f"Hi {res['display_name']},",
        "",
        f"A new {bill['category']} bill from {bill['vendor_name']} has been approved.",
        f"Your Share: {format_minor_units(share_cents, currency)} (Due {due_label})",
        "",
        "--- Transparent Math ---",
        f"New Charges: {format_minor_units(int(bill['new_charges_cents']), currency)}",
    ]
    if int(bill["previous_balance_cents"]) > 0:
        lines.append(
            f"Carried-Over Arrears Excluded: {format_minor_units(int(bill['previous_balance_cents']), currency)}"
        )
    if total_days > 0:
        lines.append(f"Occupancy Proration: {occ_days} / {total_days} days")
    if cent_delta != 0:
        lines.append(f"Hamilton Cent-Debt Adjustment: {cent_delta} micro-units")

    lines.extend(["", "--- Australian Payment Instructions ---"])
    if hs and hs["house_payid_value"]:
        lines.append(f"PayID ({hs['house_payid_type']}): {hs['house_payid_value']}")
    if hs and hs["house_bsb"] and hs["house_account_number"]:
        lines.append(f"BSB / Account: {hs['house_bsb']} / {hs['house_account_number']}")
    lines.append(f"Recommended Osko Memo Tag: {osko_tag}")
    if bill["bpay_biller_code"] and bill["bpay_crn"]:
        lines.append(f"BPAY Biller Code: {bill['bpay_biller_code']} · CRN: {bill['bpay_crn']}")

    lines.extend(
        [
            "",
            "Reply to your house admin or open ShareHouse if anything looks off to raise a dispute.",
        ]
    )
    msg.set_content("\n".join(lines))

    # Optional source PDF attachment
    if (
        options is not None
        and int(res["email_digest_attach_pdf"]) == 1
        and bill["primary_attachment_id"]
    ):
        att = conn.execute(
            "SELECT filename, storage_rel_path FROM bill_attachments WHERE id = ? AND purged_at IS NULL;",
            (str(bill["primary_attachment_id"]),),
        ).fetchone()
        if att and att["storage_rel_path"]:
            pdf_path = options.resolved_attachments_dir / str(att["storage_rel_path"])
            if pdf_path.is_file():
                msg.add_attachment(
                    pdf_path.read_bytes(),
                    maintype="application",
                    subtype="pdf",
                    filename=str(att["filename"]),
                )

    return msg


def build_weekly_digest(
    conn: sqlite3.Connection,
    *,
    resident_id: str,
) -> EmailMessage:
    hs = conn.execute("SELECT * FROM house_settings WHERE house_id = 'default';").fetchone()
    house_name = str(hs["house_name"]) if hs else "ShareHouse"
    currency = str(hs["default_currency"]) if hs else "AUD"
    res = conn.execute("SELECT * FROM residents WHERE id = ?;", (resident_id,)).fetchone()
    if res is None:
        raise ValueError(f"Resident {resident_id!r} not found")

    bal_row = conn.execute(
        """
        SELECT COALESCE(SUM(debit_cents), 0) - COALESCE(SUM(credit_cents), 0) AS bal
        FROM ledger_lines ll
        JOIN journal_entries je ON je.id = ll.journal_entry_id
        WHERE je.is_posted = 1 AND ll.account_code = '1100' AND ll.resident_id = ?;
        """,
        (resident_id,),
    ).fetchone()
    net_balance_cents = int(bal_row["bal"]) if bal_row else 0

    now = datetime.now(UTC)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    in_7d_iso = (now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")

    chores = conn.execute(
        """
        SELECT c.name, ca.due_at
        FROM chore_assignments ca
        JOIN chores c ON c.id = ca.chore_id
        WHERE ca.assigned_resident_id = ?
          AND ca.status IN ('SCHEDULED', 'DUE', 'SNOOZED', 'OVERDUE_GENTLE', 'SWAPPED')
          AND ca.due_at <= ?
        ORDER BY ca.due_at ASC;
        """,
        (resident_id, in_7d_iso),
    ).fetchall()

    events = conn.execute(
        """
        SELECT title, starts_at
        FROM house_calendar_events
        WHERE house_id = 'default' AND starts_at >= ? AND starts_at <= ?
        ORDER BY starts_at ASC;
        """,
        (now_iso, in_7d_iso),
    ).fetchall()

    supplies = conn.execute(
        "SELECT name FROM consumables WHERE house_id = 'default' AND status = 'NEEDED' ORDER BY urgency DESC;"
    ).fetchall()

    msg = EmailMessage()
    msg["Subject"] = f"[ShareHouse · {house_name}] Weekly Household Digest"
    msg["From"] = f"{house_name} <noreply@sharehouse.local>"
    msg["To"] = str(res["email"] or f"{resident_id}@sharehouse.local")

    lines = [
        f"Hi {res['display_name']},",
        "",
        f"Current Net Balance: {format_minor_units(net_balance_cents, currency)}",
    ]
    if hs and hs["house_payid_value"]:
        lines.append(f"PayID ({hs['house_payid_type']}): {hs['house_payid_value']}")
    if hs and hs["house_bsb"] and hs["house_account_number"]:
        lines.append(f"BSB / Account: {hs['house_bsb']} / {hs['house_account_number']}")

    lines.append("")
    lines.append("--- Next 7 Days: Your Chores ---")
    if chores:
        for ch in chores:
            lines.append(f"- {ch['name']} (Due {ch['due_at']})")
    else:
        lines.append("- No chores assigned in the next 7 days.")

    lines.append("")
    lines.append("--- Next 7 Days: House Calendar & Bins ---")
    bins = json.loads(str(hs["bin_schedule_json"] or "[]")) if hs else []
    if bins:
        lines.append(f"Bin Schedule: {', '.join(str(b) for b in bins)}")
    if events:
        for ev in events:
            lines.append(f"- {ev['title']} ({ev['starts_at']})")
    else:
        lines.append("- No upcoming house events.")

    lines.append("")
    lines.append("--- Needed Shared Supplies ---")
    if supplies:
        for sp in supplies:
            lines.append(f"- {sp['name']}")
    else:
        lines.append("- All supplies stocked.")

    msg.set_content("\n".join(lines))
    return msg


def _load_smtp_config(vault: SecretVault | None) -> dict[str, Any] | None:
    if vault is None:
        return None
    try:
        raw = vault.get_secret_plaintext("sys_smtp_config")
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and parsed.get("host"):
            return parsed
    except (VaultLockedError, VaultNotFoundError, ValueError):
        return None
    return None


def _send_smtp_sync(msg: EmailMessage, cfg: dict[str, Any]) -> None:
    host = str(cfg["host"])
    port = int(cfg.get("port", 587))
    use_ssl = bool(cfg.get("use_ssl", False))
    username = cfg.get("username")
    password = cfg.get("password")
    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=15) as srv:
            if username and password:
                srv.login(str(username), str(password))
            srv.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as srv:
            if cfg.get("use_starttls", True):
                srv.starttls()
            if username and password:
                srv.login(str(username), str(password))
            srv.send_message(msg)


async def send_bill_approved_digests(
    conn: sqlite3.Connection,
    *,
    bill_id: str,
    options: RuntimeOptions | None = None,
    vault: SecretVault | None = None,
    sender: EmailSender | None = None,
) -> int:
    smtp_cfg = _load_smtp_config(vault)
    if sender is None and smtp_cfg is None:
        return 0

    rows = conn.execute(
        """
        SELECT DISTINCT bs.resident_id
        FROM bill_splits bs
        JOIN residents r ON r.id = bs.resident_id
        WHERE bs.bill_id = ? AND bs.target_type = 'RESIDENT'
          AND r.is_active = 1 AND r.email_digest_enabled = 1 AND r.email IS NOT NULL;
        """,
        (bill_id,),
    ).fetchall()
    sent = 0
    for r in rows:
        msg = build_per_bill_digest(
            conn, bill_id=bill_id, resident_id=str(r["resident_id"]), options=options
        )
        if sender is not None:
            await sender(msg)
        elif smtp_cfg is not None:
            await asyncio.to_thread(_send_smtp_sync, msg, smtp_cfg)
        sent += 1
    return sent


async def send_weekly_digests(
    conn: sqlite3.Connection,
    *,
    options: RuntimeOptions | None = None,
    vault: SecretVault | None = None,
    sender: EmailSender | None = None,
) -> int:
    smtp_cfg = _load_smtp_config(vault)
    if sender is None and smtp_cfg is None:
        return 0

    rows = conn.execute(
        """
        SELECT id FROM residents
        WHERE house_id = 'default' AND is_active = 1
          AND role IN ('admin', 'member')
          AND email_digest_enabled = 1 AND email IS NOT NULL;
        """
    ).fetchall()
    sent = 0
    for r in rows:
        msg = build_weekly_digest(conn, resident_id=str(r["id"]))
        if sender is not None:
            await sender(msg)
        elif smtp_cfg is not None:
            await asyncio.to_thread(_send_smtp_sync, msg, smtp_cfg)
        sent += 1
    return sent
