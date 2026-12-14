"""Double-entry LedgerService with BEGIN IMMEDIATE 2-phase seal, reversals & arrears cross-check."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sharehouse.db.engine import begin_immediate
from sharehouse.ledger.coa import (
    ACCT_ACCRUED_UTILITY_HOLDBACK,
    ACCT_EXPENSE_ALLOCATION_RECOVERY,
    ACCT_EXPENSE_CONSUMABLES,
    ACCT_EXPENSE_LATE_FEES,
    ACCT_EXPENSE_MAINTENANCE,
    ACCT_EXPENSE_OTHER,
    ACCT_EXPENSE_RENT,
    ACCT_EXPENSE_VACANCY_ABSORPTION,
    ACCT_HOUSE_BANK,
    ACCT_HOUSE_KITTY_CASH,
    ACCT_HOUSE_KITTY_RESERVE,
    ACCT_LANDLORD_PAYABLE_RENT,
    ACCT_LANDLORD_RECEIVABLE,
    ACCT_PREPAID_RENT,
    ACCT_RESIDENT_RECEIVABLES,
    ACCT_SECURITY_BONDS_HELD,
    ACCT_SETTLEMENT_ROUNDING_CLEARING,
    ACCT_SOLAR_AND_REBATE_CREDITS,
    ACCT_VENDOR_PAYABLES,
    expense_account_for_category,
)
from sharehouse.ledger.fx import compute_fx_clearing_delta, convert_to_base_cents
from sharehouse.ledger.hamilton import hamilton_allocate
from sharehouse.ledger.splitting import (
    ComputedShare,
    LateFeePolicy,
    SplitCalculationResult,
    compute_bill_split,
    load_cent_debts,
)
from sharehouse.schemas.common import SplitStrategy, VacancyPolicy
from sharehouse.security.vault import VaultLockedError

if TYPE_CHECKING:
    from sharehouse.contracts import ServiceRegistry


class LedgerError(Exception):
    """Domain error raised by LedgerService."""

    def __init__(self, code: str, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class LedgerLineInput:
    account_code: str
    debit_cents: int = 0
    credit_cents: int = 0
    resident_id: str | None = None
    vendor_id: str | None = None
    bank_account_id: str | None = None
    cent_debt_delta_micro_units: int = 0
    memo: str | None = None


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


class LedgerService:
    """Implements LedgerServiceProtocol with strict 2-phase seal & SQLite trigger alignment."""

    def __init__(self, registry: ServiceRegistry | None = None) -> None:
        self.registry = registry

    def _emit_ha_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.registry is None or self.registry.event_bus is None:
            return
        bus = self.registry.event_bus
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(bus.emit_ha_event(event_type, payload))
        except RuntimeError:
            # No running event loop (e.g., synchronous unit test); skip background task creation
            pass

    def _resolve_actor_info(
        self,
        conn: sqlite3.Connection,
        actor_user_id: str,
    ) -> tuple[str | None, str | None, str]:
        """Return (actor_ha_user_id, actor_resident_id, actor_display_name) from actor_user_id."""
        row = conn.execute(
            "SELECT id, ha_user_id, display_name FROM residents WHERE id = ? OR ha_user_id = ? LIMIT 1;",
            (actor_user_id, actor_user_id),
        ).fetchone()
        if row is not None:
            return (
                row["ha_user_id"],
                str(row["id"]),
                str(row["display_name"]),
            )
        return (actor_user_id, None, actor_user_id)

    def _write_audit(
        self,
        conn: sqlite3.Connection,
        *,
        actor_user_id: str,
        auth_channel: str,
        action: str,
        entity_type: str,
        entity_id: str,
        diff: dict[str, Any],
    ) -> None:
        if self.registry is None:
            return
        ha_uid, res_id, disp = self._resolve_actor_info(conn, actor_user_id)
        with contextlib.suppress(VaultLockedError):
            self.registry.audit.log_event(
                conn,
                actor_ha_user_id=ha_uid,
                actor_resident_id=res_id,
                actor_display_name=disp,
                auth_channel=auth_channel,  # type: ignore[arg-type]
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                diff=diff,
                in_existing_transaction=True,
            )

    def _next_entry_number(self, conn: sqlite3.Connection, house_id: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(entry_number), 0) AS max_num FROM journal_entries WHERE house_id = ?;",
            (house_id,),
        ).fetchone()
        return int(row["max_num"]) + 1 if row is not None else 1

    def _post_entry_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        house_id: str,
        entry_type: str,
        currency: str,
        base_currency: str | None = None,
        fx_numerator: int = 1,
        fx_denominator: int = 1,
        effective_date: str,
        created_by_ha_user_id: str,
        auth_channel: str,
        memo: str,
        idempotency_key: str,
        lines: list[LedgerLineInput],
        bill_id: str | None = None,
        bank_tx_event_id: str | None = None,
        reverses_entry_id: str | None = None,
        audit_action: str = "ledger.entry_posted",
        extra_cent_debt_deltas: dict[str, int] | None = None,
    ) -> str:
        """2-phase seal inside active BEGIN IMMEDIATE transaction."""
        existing = conn.execute(
            "SELECT id FROM journal_entries WHERE idempotency_key = ?;",
            (idempotency_key,),
        ).fetchone()
        if existing is not None:
            return str(existing["id"])

        if len(lines) < 2:
            raise LedgerError(
                "unbalanced_entry", "JournalEntry requires at least 2 ledger lines", 422
            )
        total_dr = sum(line.debit_cents for line in lines)
        total_cr = sum(line.credit_cents for line in lines)
        if total_dr != total_cr or total_dr <= 0:
            raise LedgerError(
                "unbalanced_entry",
                f"JournalEntry must balance (dr={total_dr}, cr={total_cr})",
                422,
            )
        for line in lines:
            if not (
                (line.debit_cents > 0 and line.credit_cents == 0)
                or (line.credit_cents > 0 and line.debit_cents == 0)
            ):
                raise LedgerError(
                    "invalid_ledger_line",
                    "LedgerLine must be strictly single-sided positive",
                    422,
                )

        now_iso = _utc_now_iso()
        entry_id = f"je_{uuid.uuid4().hex[:20]}"
        entry_number = self._next_entry_number(conn, house_id)
        eff_base_currency = base_currency or currency

        # Phase 1: Insert unsealed journal_entries (is_posted = 0)
        conn.execute(
            """
            INSERT INTO journal_entries (
                id, house_id, entry_number, entry_type, is_posted, reverses_entry_id,
                bill_id, bank_tx_event_id, idempotency_key, currency, base_currency,
                fx_numerator, fx_denominator, effective_date, posted_at_utc,
                created_by_ha_user_id, memo
            ) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                entry_id,
                house_id,
                entry_number,
                entry_type,
                reverses_entry_id,
                bill_id,
                bank_tx_event_id,
                idempotency_key,
                currency,
                eff_base_currency,
                fx_numerator,
                fx_denominator,
                effective_date,
                now_iso,
                created_by_ha_user_id,
                memo,
            ),
        )

        # Insert all single-sided ledger lines and update resident_cent_debts
        for line in lines:
            line_id = f"ll_{uuid.uuid4().hex[:20]}"
            conn.execute(
                """
                INSERT INTO ledger_lines (
                    id, journal_entry_id, account_code, resident_id, vendor_id,
                    bank_account_id, debit_cents, credit_cents, cent_debt_delta_micro_units, memo
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    line_id,
                    entry_id,
                    line.account_code,
                    line.resident_id,
                    line.vendor_id,
                    line.bank_account_id,
                    line.debit_cents,
                    line.credit_cents,
                    line.cent_debt_delta_micro_units,
                    line.memo,
                ),
            )
            if line.resident_id is not None and line.cent_debt_delta_micro_units != 0:
                conn.execute(
                    """
                    INSERT INTO resident_cent_debts (
                        house_id, currency, resident_id, cent_debt_micro_units, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(house_id, currency, resident_id) DO UPDATE SET
                        cent_debt_micro_units = cent_debt_micro_units + excluded.cent_debt_micro_units,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        house_id,
                        eff_base_currency,
                        line.resident_id,
                        line.cent_debt_delta_micro_units,
                        now_iso,
                    ),
                )

        if extra_cent_debt_deltas:
            for rid, delta in sorted(extra_cent_debt_deltas.items()):
                if delta != 0:
                    conn.execute(
                        """
                        INSERT INTO resident_cent_debts (
                            house_id, currency, resident_id, cent_debt_micro_units, updated_at
                        ) VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(house_id, currency, resident_id) DO UPDATE SET
                            cent_debt_micro_units = cent_debt_micro_units + excluded.cent_debt_micro_units,
                            updated_at = excluded.updated_at;
                        """,
                        (
                            house_id,
                            eff_base_currency,
                            rid,
                            delta,
                            now_iso,
                        ),
                    )

        # Append audit event inside same transaction
        self._write_audit(
            conn,
            actor_user_id=created_by_ha_user_id,
            auth_channel=auth_channel,
            action=audit_action,
            entity_type="journal_entry",
            entity_id=entry_id,
            diff={
                "entry_type": entry_type,
                "entry_number": entry_number,
                "bill_id": bill_id,
                "currency": eff_base_currency,
                "total_cents": total_dr,
                "reverses_entry_id": reverses_entry_id,
            },
        )

        # Phase 2: Seal journal_entry (triggers trg_journal_entries_seal_balance)
        conn.execute(
            "UPDATE journal_entries SET is_posted = 1 WHERE id = ?;",
            (entry_id,),
        )
        return entry_id

    def _run_in_tx(self, conn: sqlite3.Connection, in_existing_tx: bool, fn: Any) -> Any:
        if in_existing_tx or conn.in_transaction:
            return fn()
        with begin_immediate(conn):
            return fn()

    def post_bill_approval(
        self,
        conn: sqlite3.Connection,
        bill_id: str,
        actor_user_id: str,
        auth_channel: str,
        *,
        split_strategy: SplitStrategy | None = None,
        vacancy_policy: VacancyPolicy | None = None,
        paid_by_resident_id: str | None = None,
        late_fee_policy: LateFeePolicy | None = None,
        use_submeter_kwh: bool = False,
        fixed_cents_by_resident: dict[str, int] | None = None,
        bps_by_resident: dict[str, int] | None = None,
        line_item_assignments: list[dict[str, Any]] | None = None,
        fx_numerator: int | None = None,
        fx_denominator: int | None = None,
        fx_source: str | None = None,
        fx_fee_cents: int | None = None,
        override_memo: str | None = None,
        participant_resident_ids: list[str] | None = None,
        submeter_wh_by_resident: dict[str, int] | None = None,
        submeter_coverage_pct: float | None = None,
        submeter_max_gap_hours: float | None = None,
        in_existing_transaction: bool = False,
    ) -> str:
        """Approve a DRAFT/NEEDS_REVIEW bill, persist bill_splits, and seal double-entry journal."""

        def _execute() -> str:
            bill_row = conn.execute(
                "SELECT * FROM bills WHERE id = ?;",
                (bill_id,),
            ).fetchone()
            if bill_row is None:
                raise LedgerError("bill_not_found", f"Bill {bill_id!r} not found", 404)

            status = str(bill_row["status"])
            if status not in ("DRAFT", "NEEDS_REVIEW"):
                raise LedgerError(
                    "bill_not_approvable",
                    f"Bill {bill_id!r} is in status {status!r} and cannot be approved",
                    409,
                )
            if str(bill_row["validation_status"]) == "FAIL":
                raise LedgerError(
                    "bill_validation_failed",
                    "Bill with validation_status='FAIL' cannot be approved",
                    422,
                )

            house_id = str(bill_row["house_id"])
            hs_row = conn.execute(
                "SELECT default_currency, vacancy_policy, late_fee_policy, default_split_strategy FROM house_settings WHERE house_id = ?;",
                (house_id,),
            ).fetchone()

            eff_split_strategy: SplitStrategy = split_strategy or bill_row["split_strategy"]
            eff_vacancy_policy: VacancyPolicy = vacancy_policy or bill_row["vacancy_policy_applied"]
            eff_late_fee_policy: LateFeePolicy = late_fee_policy or (
                str(hs_row["late_fee_policy"]) if hs_row else "shared_equal"
            )  # type: ignore[assignment]
            eff_paid_by = (
                paid_by_resident_id
                if paid_by_resident_id is not None
                else bill_row["paid_by_resident_id"]
            )
            eff_fx_num = fx_numerator if fx_numerator is not None else int(bill_row["fx_numerator"])
            eff_fx_den = (
                fx_denominator if fx_denominator is not None else int(bill_row["fx_denominator"])
            )
            eff_fx_fee = fx_fee_cents if fx_fee_cents is not None else int(bill_row["fx_fee_cents"])
            eff_fx_src = fx_source if fx_source is not None else bill_row["fx_source"]

            prev_bal = int(bill_row["previous_balance_cents"])
            pmts_rec = int(bill_row["payments_received_cents"])
            new_chg = int(bill_row["new_charges_cents"])
            adj_cred = int(bill_row["adjustments_credits_cents"])
            total_due = int(bill_row["total_amount_due_cents"])

            if prev_bal - pmts_rec + new_chg + adj_cred != total_due:
                raise LedgerError(
                    "accounting_invariant_mismatch",
                    "previous_balance_cents - payments_received_cents + new_charges_cents + adjustments_credits_cents != total_amount_due_cents",
                    422,
                )

            # Persist any line_item_assignments overrides before splitting/locking
            if line_item_assignments:
                line_rows = conn.execute(
                    "SELECT id, line_order FROM bill_line_items WHERE bill_id = ? ORDER BY line_order ASC, id ASC;",
                    (bill_id,),
                ).fetchall()
                for item in line_item_assignments:
                    idx = int(item["line_index"])
                    if 0 <= idx < len(line_rows):
                        target_line_id = int(line_rows[idx]["id"])
                        alloc_mode = str(item["allocation_mode"])
                        assigned_json = json.dumps(list(item.get("assigned_resident_ids") or []))
                        conn.execute(
                            """
                            UPDATE bill_line_items
                               SET allocation_mode = ?, assigned_resident_ids_json = ?
                             WHERE id = ?;
                            """,
                            (alloc_mode, assigned_json, target_line_id),
                        )

            split_res: SplitCalculationResult = compute_bill_split(
                conn,
                bill_id=bill_id,
                split_strategy=eff_split_strategy,
                vacancy_policy=eff_vacancy_policy,
                late_fee_policy=eff_late_fee_policy,
                use_submeter_kwh=use_submeter_kwh,
                fixed_cents_by_resident=fixed_cents_by_resident,
                bps_by_resident=bps_by_resident,
                line_item_assignments=line_item_assignments,
                participant_resident_ids=participant_resident_ids,
                submeter_wh_by_resident=submeter_wh_by_resident,
                submeter_coverage_pct=submeter_coverage_pct,
                submeter_max_gap_hours=submeter_max_gap_hours,
                fx_numerator=eff_fx_num,
                fx_denominator=eff_fx_den,
                fx_fee_cents=eff_fx_fee,
            )

            now_iso = _utc_now_iso()
            _, approver_res_id, _ = self._resolve_actor_info(conn, actor_user_id)
            base_principal = split_res.base_splittable_principal_cents
            final_status = "PAID_ZERO" if base_principal == 0 else "APPROVED"

            # Arrears cross-check against 2010:<vendor_id>
            overdue_carryover = prev_bal - pmts_rec
            vendor_id: str | None = bill_row["vendor_id"]
            if overdue_carryover > 0:
                ledger_unpaid_vendor = 0
                if vendor_id is not None:
                    vrow = conn.execute(
                        """
                        SELECT COALESCE(SUM(ll.credit_cents), 0) - COALESCE(SUM(ll.debit_cents), 0) AS bal
                        FROM ledger_lines ll
                        JOIN journal_entries je ON je.id = ll.journal_entry_id
                        WHERE je.house_id = ? AND je.is_posted = 1
                          AND ll.account_code = ? AND ll.vendor_id = ?;
                        """,
                        (house_id, ACCT_VENDOR_PAYABLES, vendor_id),
                    ).fetchone()
                    if vrow is not None:
                        ledger_unpaid_vendor = max(0, int(vrow["bal"]))
                pmt_not_credited = overdue_carryover > ledger_unpaid_vendor
                self._emit_ha_event(
                    "sharehouse_arrears_detected",
                    {
                        "bill_id": bill_id,
                        "vendor_id": vendor_id,
                        "overdue_carryover_cents": overdue_carryover,
                        "ledger_unpaid_vendor_cents": ledger_unpaid_vendor,
                        "prior_bill_marked_paid": pmt_not_credited,
                        "payment_not_credited_alert": pmt_not_credited,
                        "severity": "critical" if pmt_not_credited else "warning",
                        "discrepancy_cents": max(0, overdue_carryover - ledger_unpaid_vendor),
                    },
                )

            # Clear any existing draft splits and persist final bill_splits + line allocations
            conn.execute("DELETE FROM bill_splits WHERE bill_id = ?;", (bill_id,))
            conn.execute("DELETE FROM bill_line_item_allocations WHERE bill_id = ?;", (bill_id,))

            for sh in split_res.shares:
                split_id = f"bs_{uuid.uuid4().hex[:18]}"
                split_status = "PAID" if sh.share_cents == 0 else "OPEN"
                conn.execute(
                    """
                    INSERT INTO bill_splits (
                        id, bill_id, target_type, resident_id, occupied_days, total_period_days,
                        weight_numerator, weight_denominator, supply_share_cents, usage_share_cents,
                        share_cents, paid_cents, cent_debt_delta_micro_units, status, due_date,
                        settled_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        split_id,
                        bill_id,
                        sh.target_type,
                        sh.resident_id,
                        sh.occupied_days,
                        sh.total_period_days,
                        sh.weight_numerator,
                        sh.weight_denominator,
                        sh.supply_share_cents,
                        sh.usage_share_cents,
                        sh.share_cents,
                        sh.cent_debt_delta_micro_units,
                        split_status,
                        bill_row["due_date"],
                        now_iso if split_status == "PAID" else None,
                        now_iso,
                        now_iso,
                    ),
                )

            for la in split_res.line_allocations:
                if la.bill_line_item_id is not None:
                    conn.execute(
                        """
                        INSERT INTO bill_line_item_allocations (
                            id, bill_line_item_id, bill_id, resident_id, share_cents, tax_share_cents, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            f"bla_{uuid.uuid4().hex[:18]}",
                            la.bill_line_item_id,
                            bill_id,
                            la.resident_id,
                            la.share_cents,
                            la.tax_share_cents,
                            now_iso,
                        ),
                    )

            # Update bill metadata & transition status atomically BEFORE post-approval lock triggers engage
            conn.execute(
                """
                UPDATE bills
                   SET split_strategy = ?,
                       vacancy_policy_applied = ?,
                       paid_by_resident_id = ?,
                       personal_excluded_cents = ?,
                       fx_numerator = ?,
                       fx_denominator = ?,
                       fx_source = ?,
                       fx_fee_cents = ?,
                       base_splittable_principal_cents = ?,
                       status = ?,
                       approved_by_resident_id = ?,
                       approved_at = ?,
                       updated_at = ?
                 WHERE id = ?;
                """,
                (
                    eff_split_strategy,
                    eff_vacancy_policy,
                    eff_paid_by,
                    split_res.personal_excluded_cents,
                    eff_fx_num,
                    eff_fx_den,
                    eff_fx_src,
                    eff_fx_fee,
                    base_principal,
                    final_status,
                    approver_res_id,
                    now_iso,
                    now_iso,
                    bill_id,
                ),
            )

            # Increment vendor_profiles.prior_approved_bills_count if linked
            if vendor_id is not None:
                conn.execute(
                    """
                    UPDATE vendor_profiles
                       SET prior_approved_bills_count = prior_approved_bills_count + 1,
                           updated_at = ?
                     WHERE id = ?;
                    """,
                    (now_iso, vendor_id),
                )

            if base_principal == 0:
                self._write_audit(
                    conn,
                    actor_user_id=actor_user_id,
                    auth_channel=auth_channel,
                    action="bill.approved_zero",
                    entity_type="bill",
                    entity_id=bill_id,
                    diff={"status": "PAID_ZERO", "memo": override_memo or ""},
                )
                self._emit_ha_event(
                    "sharehouse_bill_approved",
                    {"bill_id": bill_id, "status": "PAID_ZERO", "principal_cents": 0},
                )
                return ""

            # Build balanced double-entry ledger lines
            lines = self._build_bill_ledger_lines(
                bill_row=bill_row,
                split_res=split_res,
                paid_by_resident_id=eff_paid_by,
                vacancy_policy=eff_vacancy_policy,
            )
            extra_deltas: dict[str, int] = {}
            for sh in split_res.shares:
                if (
                    sh.target_type == "RESIDENT"
                    and sh.resident_id is not None
                    and sh.share_cents == 0
                    and sh.cent_debt_delta_micro_units != 0
                ):
                    extra_deltas[sh.resident_id] = (
                        extra_deltas.get(sh.resident_id, 0) + sh.cent_debt_delta_micro_units
                    )

            entry_type = "CREDIT_NOTE" if base_principal < 0 else "BILL_POST"
            memo = (
                override_memo
                or f"{bill_row['vendor_name']} ({bill_row['category']}) {bill_row['issue_date']}"
            )
            entry_id = self._post_entry_in_tx(
                conn,
                house_id=house_id,
                entry_type=entry_type,
                currency=split_res.currency,
                base_currency=split_res.base_currency,
                fx_numerator=eff_fx_num,
                fx_denominator=eff_fx_den,
                effective_date=str(bill_row["issue_date"]),
                created_by_ha_user_id=actor_user_id,
                auth_channel=auth_channel,
                memo=memo,
                idempotency_key=f"bill_post:{bill_id}:v1",
                lines=lines,
                bill_id=bill_id,
                audit_action="bill.approved",
                extra_cent_debt_deltas=extra_deltas,
            )

            self._emit_ha_event(
                "sharehouse_bill_approved",
                {
                    "bill_id": bill_id,
                    "journal_entry_id": entry_id,
                    "status": final_status,
                    "base_splittable_principal_cents": base_principal,
                    "currency": split_res.base_currency,
                },
            )
            return entry_id

        return str(self._run_in_tx(conn, in_existing_transaction, _execute))

    def _build_bill_ledger_lines(
        self,
        *,
        bill_row: sqlite3.Row,
        split_res: SplitCalculationResult,
        paid_by_resident_id: str | None,
        vacancy_policy: VacancyPolicy,
    ) -> list[LedgerLineInput]:
        base_principal = split_res.base_splittable_principal_cents
        category = str(bill_row["category"])
        vendor_id: str | None = bill_row["vendor_id"]
        payment_method = str(bill_row["payment_method"])
        is_autopay_payer = (
            payment_method in ("autopay", "direct_debit", "payto")
            and paid_by_resident_id is not None
        )

        lines: list[LedgerLineInput] = []

        if base_principal > 0:
            expense_code = expense_account_for_category(category)
            house_fund_cents = sum(
                s.share_cents for s in split_res.shares if s.target_type == "HOUSE_FUND"
            )
            late_fee_cents = split_res.late_fee_cents

            # Gross 5xxx expenses (avoid double-counting when vacancy is routed to 5110)
            vacant_5110 = house_fund_cents if vacancy_policy == "charge_house_fund" else 0
            core_5xxx = base_principal - vacant_5110 - late_fee_cents
            if core_5xxx < 0:
                core_5xxx = base_principal - vacant_5110
                late_fee_cents = 0

            if core_5xxx > 0:
                lines.append(
                    LedgerLineInput(
                        account_code=expense_code,
                        debit_cents=core_5xxx,
                        vendor_id=vendor_id,
                        memo=f"Gross {category} expense",
                    )
                )
            if vacant_5110 > 0:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_EXPENSE_VACANCY_ABSORPTION,
                        debit_cents=vacant_5110,
                        memo="Vacancy absorption expense",
                    )
                )
            if late_fee_cents > 0:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_EXPENSE_LATE_FEES,
                        debit_cents=late_fee_cents,
                        vendor_id=vendor_id,
                        memo="Late fees & interest",
                    )
                )

            # Credit 1100:<payer> for autopay/direct-debit/payto fronted by resident, else 2010:<vendor>
            if is_autopay_payer:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_RESIDENT_RECEIVABLES,
                        credit_cents=base_principal,
                        resident_id=paid_by_resident_id,
                        memo="Payer reimbursement credit",
                    )
                )
            else:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_VENDOR_PAYABLES,
                        credit_cents=base_principal,
                        vendor_id=vendor_id,
                        memo="Vendor payable",
                    )
                )

            # Allocation side: Dr 1100:<resident> / 3020 / 1200, Cr 4900
            for sh in split_res.shares:
                if sh.share_cents > 0:
                    lines.extend(self._share_to_allocation_lines(sh, positive=True))
                elif sh.share_cents < 0:
                    lines.extend(self._share_to_allocation_lines(sh, positive=False))
            lines.append(
                LedgerLineInput(
                    account_code=ACCT_EXPENSE_ALLOCATION_RECOVERY,
                    credit_cents=base_principal,
                    memo="Expense allocation recovery",
                )
            )
            return lines

        # Negative principal (Credit Note / Solar Feed-In)
        mag = abs(base_principal)
        if is_autopay_payer:
            lines.append(
                LedgerLineInput(
                    account_code=ACCT_RESIDENT_RECEIVABLES,
                    debit_cents=mag,
                    resident_id=paid_by_resident_id,
                    memo="Credit note adjustment to payer",
                )
            )
        else:
            lines.append(
                LedgerLineInput(
                    account_code=ACCT_VENDOR_PAYABLES,
                    debit_cents=mag,
                    vendor_id=vendor_id,
                    memo="Vendor credit note reduction",
                )
            )
        lines.append(
            LedgerLineInput(
                account_code=ACCT_SOLAR_AND_REBATE_CREDITS,
                credit_cents=mag,
                vendor_id=vendor_id,
                memo="Solar feed-in / rebate credit",
            )
        )
        lines.append(
            LedgerLineInput(
                account_code=ACCT_EXPENSE_ALLOCATION_RECOVERY,
                debit_cents=mag,
                memo="Credit note allocation recovery",
            )
        )
        for sh in split_res.shares:
            if sh.share_cents < 0:
                lines.extend(self._share_to_allocation_lines(sh, positive=False))
            elif sh.share_cents > 0:
                lines.extend(self._share_to_allocation_lines(sh, positive=True))
        return lines

    def _share_to_allocation_lines(
        self, sh: ComputedShare, *, positive: bool
    ) -> list[LedgerLineInput]:
        amt = abs(sh.share_cents)
        if amt == 0:
            return []
        if sh.target_type == "RESIDENT":
            return [
                LedgerLineInput(
                    account_code=ACCT_RESIDENT_RECEIVABLES,
                    debit_cents=amt if positive else 0,
                    credit_cents=0 if positive else amt,
                    resident_id=sh.resident_id,
                    cent_debt_delta_micro_units=sh.cent_debt_delta_micro_units,
                    memo="Bill share allocation",
                )
            ]
        if sh.target_type == "HOUSE_FUND":
            return [
                LedgerLineInput(
                    account_code=ACCT_HOUSE_KITTY_RESERVE,
                    debit_cents=amt if positive else 0,
                    credit_cents=0 if positive else amt,
                    memo="House fund vacancy share",
                )
            ]
        return [
            LedgerLineInput(
                account_code=ACCT_LANDLORD_RECEIVABLE,
                debit_cents=amt if positive else 0,
                credit_cents=0 if positive else amt,
                memo="Landlord vacancy share",
            )
        ]

    def reverse_entry(
        self,
        conn: sqlite3.Connection,
        *,
        entry_id: str,
        actor_user_id: str,
        auth_channel: str,
        memo: str,
        in_existing_transaction: bool = False,
    ) -> str:
        """Atomically post a reversing journal entry swapping debit/credit and negating cent_debt_delta."""

        def _execute() -> str:
            orig = conn.execute(
                "SELECT * FROM journal_entries WHERE id = ?;",
                (entry_id,),
            ).fetchone()
            if orig is None:
                raise LedgerError("entry_not_found", f"JournalEntry {entry_id!r} not found", 404)
            if int(orig["is_posted"]) != 1:
                raise LedgerError("entry_unsealed", "Cannot reverse unsealed journal entry", 409)

            already = conn.execute(
                "SELECT id FROM journal_entries WHERE reverses_entry_id = ?;",
                (entry_id,),
            ).fetchone()
            if already is not None:
                raise LedgerError(
                    "entry_already_reversed",
                    f"JournalEntry {entry_id!r} has already been reversed",
                    409,
                )

            orig_lines = conn.execute(
                "SELECT * FROM ledger_lines WHERE journal_entry_id = ? ORDER BY id ASC;",
                (entry_id,),
            ).fetchall()
            rev_lines = [
                LedgerLineInput(
                    account_code=str(r["account_code"]),
                    debit_cents=int(r["credit_cents"]),
                    credit_cents=int(r["debit_cents"]),
                    resident_id=r["resident_id"],
                    vendor_id=r["vendor_id"],
                    bank_account_id=r["bank_account_id"],
                    cent_debt_delta_micro_units=-int(r["cent_debt_delta_micro_units"]),
                    memo=f"Reversal: {memo}",
                )
                for r in orig_lines
            ]

            extra_deltas: dict[str, int] = {}
            if orig["bill_id"] is not None and str(orig["entry_type"]) in (
                "BILL_POST",
                "CREDIT_NOTE",
            ):
                zero_split_rows = conn.execute(
                    """
                    SELECT resident_id, cent_debt_delta_micro_units
                    FROM bill_splits
                    WHERE bill_id = ?
                      AND target_type = 'RESIDENT'
                      AND resident_id IS NOT NULL
                      AND share_cents = 0
                      AND cent_debt_delta_micro_units != 0;
                    """,
                    (str(orig["bill_id"]),),
                ).fetchall()
                for zr in zero_split_rows:
                    z_rid = str(zr["resident_id"])
                    extra_deltas[z_rid] = extra_deltas.get(z_rid, 0) - int(
                        zr["cent_debt_delta_micro_units"]
                    )

            return self._post_entry_in_tx(
                conn,
                house_id=str(orig["house_id"]),
                entry_type="BILL_REVERSAL",
                currency=str(orig["currency"]),
                base_currency=str(orig["base_currency"]),
                fx_numerator=int(orig["fx_numerator"]),
                fx_denominator=int(orig["fx_denominator"]),
                effective_date=_today_iso(),
                created_by_ha_user_id=actor_user_id,
                auth_channel=auth_channel,
                memo=memo,
                idempotency_key=f"bill_rev:{entry_id}",
                lines=rev_lines,
                bill_id=orig["bill_id"],
                reverses_entry_id=entry_id,
                audit_action="ledger.entry_reversed",
                extra_cent_debt_deltas=extra_deltas,
            )

        return str(self._run_in_tx(conn, in_existing_transaction, _execute))

    def reverse_and_replace_bill(
        self,
        conn: sqlite3.Connection,
        old_bill_id: str,
        new_bill_id: str,
        actor_user_id: str,
        auth_channel: str,
        *,
        memo: str = "Amended bill replacement",
        split_strategy: SplitStrategy | None = None,
        vacancy_policy: VacancyPolicy | None = None,
        paid_by_resident_id: str | None = None,
        late_fee_policy: LateFeePolicy | None = None,
        use_submeter_kwh: bool = False,
        fixed_cents_by_resident: dict[str, int] | None = None,
        bps_by_resident: dict[str, int] | None = None,
        line_item_assignments: list[dict[str, Any]] | None = None,
        fx_numerator: int | None = None,
        fx_denominator: int | None = None,
        fx_source: str | None = None,
        fx_fee_cents: int | None = None,
        submeter_wh_by_resident: dict[str, int] | None = None,
        submeter_coverage_pct: float | None = None,
        submeter_max_gap_hours: float | None = None,
        in_existing_transaction: bool = False,
    ) -> tuple[str, str]:
        """Atomically reverse old_bill_id, void it (VOIDED_AMENDED), and post replacement new_bill_id."""

        def _execute() -> tuple[str, str]:
            old_bill = conn.execute(
                "SELECT id, status FROM bills WHERE id = ?;",
                (old_bill_id,),
            ).fetchone()
            if old_bill is None:
                raise LedgerError("bill_not_found", f"Original bill {old_bill_id!r} not found", 404)
            old_status = str(old_bill["status"])
            if old_status == "VOIDED_AMENDED":
                raise LedgerError(
                    "bill_already_voided",
                    f"Bill {old_bill_id!r} is already VOIDED_AMENDED",
                    409,
                )
            if old_status == "PAID":
                raise LedgerError(
                    "bill_already_paid",
                    f"Bill {old_bill_id!r} is already PAID and cannot be voided; post an adjustment/credit note instead",
                    409,
                )
            if old_status not in ("APPROVED", "PARTIALLY_PAID", "DISPUTED", "PAID_ZERO"):
                raise LedgerError(
                    "bill_not_voidable",
                    f"Bill {old_bill_id!r} in status {old_status!r} cannot be voided",
                    409,
                )

            orig_entry = conn.execute(
                """
                SELECT id FROM journal_entries
                WHERE bill_id = ? AND is_posted = 1 AND entry_type IN ('BILL_POST', 'CREDIT_NOTE')
                ORDER BY entry_number DESC LIMIT 1;
                """,
                (old_bill_id,),
            ).fetchone()

            rev_entry_id = ""
            if orig_entry is not None:
                rev_entry_id = self.reverse_entry(
                    conn,
                    entry_id=str(orig_entry["id"]),
                    actor_user_id=actor_user_id,
                    auth_channel=auth_channel,
                    memo=memo,
                    in_existing_transaction=True,
                )

            now_iso = _utc_now_iso()
            conn.execute(
                "UPDATE bills SET status = 'VOIDED_AMENDED', updated_at = ? WHERE id = ?;",
                (now_iso, old_bill_id),
            )
            conn.execute(
                "UPDATE bill_splits SET status = 'VOIDED', updated_at = ? WHERE bill_id = ?;",
                (now_iso, old_bill_id),
            )

            new_entry_id = self.post_bill_approval(
                conn,
                new_bill_id,
                actor_user_id,
                auth_channel,
                split_strategy=split_strategy,
                vacancy_policy=vacancy_policy,
                paid_by_resident_id=paid_by_resident_id,
                late_fee_policy=late_fee_policy,
                use_submeter_kwh=use_submeter_kwh,
                fixed_cents_by_resident=fixed_cents_by_resident,
                bps_by_resident=bps_by_resident,
                line_item_assignments=line_item_assignments,
                fx_numerator=fx_numerator,
                fx_denominator=fx_denominator,
                fx_source=fx_source,
                fx_fee_cents=fx_fee_cents,
                submeter_wh_by_resident=submeter_wh_by_resident,
                submeter_coverage_pct=submeter_coverage_pct,
                submeter_max_gap_hours=submeter_max_gap_hours,
                override_memo=memo,
                in_existing_transaction=True,
            )
            return (rev_entry_id, new_entry_id)

        res: tuple[str, str] = self._run_in_tx(conn, in_existing_transaction, _execute)
        return res

    def post_payment_inflow(
        self,
        conn: sqlite3.Connection,
        *,
        house_id: str = "default",
        resident_id: str,
        amount_cents: int,
        currency: str,
        effective_date: str,
        actor_user_id: str,
        auth_channel: str,
        bank_account_id: str | None = None,
        bank_tx_event_id: str | None = None,
        bill_id: str | None = None,
        memo: str = "",
        idempotency_key: str | None = None,
        bill_ids: list[str] | None = None,
        in_existing_transaction: bool = False,
    ) -> str:
        """Post Dr 1010 / Cr 1100:<resident_id> and optionally apply to open bill_splits."""
        if amount_cents <= 0:
            raise LedgerError("invalid_amount", "Payment inflow must be positive", 422)

        def _execute() -> str:
            idem = idempotency_key or (
                f"bank_tx:{bank_tx_event_id}"
                if bank_tx_event_id
                else f"pmt_in:{uuid.uuid4().hex[:16]}"
            )
            lines = [
                LedgerLineInput(
                    account_code=ACCT_HOUSE_BANK,
                    debit_cents=amount_cents,
                    bank_account_id=bank_account_id,
                    memo=memo or "Resident payment inflow",
                ),
                LedgerLineInput(
                    account_code=ACCT_RESIDENT_RECEIVABLES,
                    credit_cents=amount_cents,
                    resident_id=resident_id,
                    memo=memo or "Resident payment credit",
                ),
            ]
            entry_id = self._post_entry_in_tx(
                conn,
                house_id=house_id,
                entry_type="PAYMENT_INFLOW",
                currency=currency,
                effective_date=effective_date,
                created_by_ha_user_id=actor_user_id,
                auth_channel=auth_channel,
                memo=memo or f"Inflow from {resident_id}",
                idempotency_key=idem,
                lines=lines,
                bill_id=bill_id,
                bank_tx_event_id=bank_tx_event_id,
                audit_action="payment.inflow_posted",
            )

            target_bills = list(bill_ids or ([bill_id] if bill_id else []))
            if target_bills:
                self._apply_resident_payment_to_splits(
                    conn,
                    resident_id=resident_id,
                    amount_cents=amount_cents,
                    bill_ids=target_bills,
                )

            self._emit_ha_event(
                "sharehouse_payment_confirmed",
                {
                    "journal_entry_id": entry_id,
                    "payment_type": "resident_inflow",
                    "resident_id": resident_id,
                    "amount_cents": amount_cents,
                    "currency": currency,
                },
            )
            return entry_id

        return str(self._run_in_tx(conn, in_existing_transaction, _execute))

    def _apply_resident_payment_to_splits(
        self,
        conn: sqlite3.Connection,
        *,
        resident_id: str,
        amount_cents: int,
        bill_ids: list[str],
    ) -> None:
        remaining = amount_cents
        now_iso = _utc_now_iso()
        placeholders = ",".join("?" for _ in bill_ids)
        rows = conn.execute(
            f"""
            SELECT id, share_cents, paid_cents
            FROM bill_splits
            WHERE resident_id = ?
              AND target_type = 'RESIDENT'
              AND bill_id IN ({placeholders})
              AND status IN ('OPEN', 'PARTIALLY_PAID')
            ORDER BY due_date ASC, created_at ASC;
            """,
            (resident_id, *bill_ids),
        ).fetchall()
        for r in rows:
            if remaining <= 0:
                break
            open_amt = max(0, int(r["share_cents"]) - int(r["paid_cents"]))
            if open_amt == 0:
                continue
            apply_amt = min(remaining, open_amt)
            new_paid = int(r["paid_cents"]) + apply_amt
            new_status = "PAID" if new_paid >= int(r["share_cents"]) else "PARTIALLY_PAID"
            conn.execute(
                """
                UPDATE bill_splits
                   SET paid_cents = ?, status = ?, settled_at = ?, updated_at = ?
                 WHERE id = ?;
                """,
                (
                    new_paid,
                    new_status,
                    now_iso if new_status == "PAID" else None,
                    now_iso,
                    str(r["id"]),
                ),
            )
            remaining -= apply_amt

    def post_vendor_payment(
        self,
        conn: sqlite3.Connection,
        *,
        house_id: str = "default",
        vendor_id: str,
        bill_id: str,
        amount_cents: int,
        currency: str,
        effective_date: str,
        actor_user_id: str,
        auth_channel: str,
        bank_account_id: str | None = None,
        bank_tx_event_id: str | None = None,
        memo: str = "",
        idempotency_key: str | None = None,
        settled_base_amount_cents: int | None = None,
        in_existing_transaction: bool = False,
    ) -> str:
        """Post Dr 2010:<vendor_id> / Cr 1010 (+ 3900 FX clearing delta if settled differs)."""
        if amount_cents <= 0:
            raise LedgerError("invalid_amount", "Vendor payment must be positive", 422)

        def _execute() -> str:
            bill_row = conn.execute(
                """
                SELECT id, status, base_splittable_principal_cents, new_charges_cents,
                       adjustments_credits_cents, personal_excluded_cents, base_currency
                FROM bills
                WHERE id = ?;
                """,
                (bill_id,),
            ).fetchone()
            if bill_row is None:
                raise LedgerError("bill_not_found", f"Bill {bill_id!r} not found", 404)

            idem = idempotency_key or (
                f"bank_tx:{bank_tx_event_id}"
                if bank_tx_event_id
                else f"vendor_pmt:{bill_id}:{uuid.uuid4().hex[:12]}"
            )
            eff_settled = (
                settled_base_amount_cents if settled_base_amount_cents is not None else amount_cents
            )
            delta = compute_fx_clearing_delta(eff_settled, amount_cents)

            lines: list[LedgerLineInput] = [
                LedgerLineInput(
                    account_code=ACCT_VENDOR_PAYABLES,
                    debit_cents=amount_cents,
                    vendor_id=vendor_id,
                    memo=memo or "Vendor payable settlement",
                ),
                LedgerLineInput(
                    account_code=ACCT_HOUSE_BANK,
                    credit_cents=eff_settled,
                    bank_account_id=bank_account_id,
                    memo=memo or "House bank vendor disbursement",
                ),
            ]
            if delta > 0:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_SETTLEMENT_ROUNDING_CLEARING,
                        debit_cents=delta,
                        memo="FX settlement clearing delta",
                    )
                )
            elif delta < 0:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_SETTLEMENT_ROUNDING_CLEARING,
                        credit_cents=abs(delta),
                        memo="FX settlement clearing delta",
                    )
                )

            entry_id = self._post_entry_in_tx(
                conn,
                house_id=house_id,
                entry_type="VENDOR_PAYMENT",
                currency=str(bill_row["base_currency"] or currency),
                effective_date=effective_date,
                created_by_ha_user_id=actor_user_id,
                auth_channel=auth_channel,
                memo=memo or f"Vendor payment for {bill_id}",
                idempotency_key=idem,
                lines=lines,
                bill_id=bill_id,
                bank_tx_event_id=bank_tx_event_id,
                audit_action="payment.vendor_posted",
            )

            # Update bill payment status based on cumulative VENDOR_PAYMENT debits
            paid_row = conn.execute(
                """
                SELECT COALESCE(SUM(ll.debit_cents), 0) AS paid_sum
                FROM ledger_lines ll
                JOIN journal_entries je ON je.id = ll.journal_entry_id
                WHERE je.bill_id = ? AND je.is_posted = 1 AND je.entry_type = 'VENDOR_PAYMENT'
                  AND ll.account_code = ?;
                """,
                (bill_id, ACCT_VENDOR_PAYABLES),
            ).fetchone()
            total_paid = int(paid_row["paid_sum"]) if paid_row is not None else amount_cents
            expected_total = (
                int(bill_row["base_splittable_principal_cents"])
                if bill_row["base_splittable_principal_cents"] is not None
                else (
                    int(bill_row["new_charges_cents"])
                    + int(bill_row["adjustments_credits_cents"])
                    - int(bill_row["personal_excluded_cents"])
                )
            )
            cur_status = str(bill_row["status"])
            if cur_status in ("APPROVED", "PARTIALLY_PAID", "DISPUTED"):
                new_status = "PAID" if total_paid >= expected_total else "PARTIALLY_PAID"
                if new_status != cur_status:
                    conn.execute(
                        "UPDATE bills SET status = ?, updated_at = ? WHERE id = ?;",
                        (new_status, _utc_now_iso(), bill_id),
                    )
            return entry_id

        return str(self._run_in_tx(conn, in_existing_transaction, _execute))

    def post_peer_settlement(
        self,
        conn: sqlite3.Connection,
        *,
        house_id: str = "default",
        from_resident_id: str,
        to_resident_id: str,
        amount_cents: int,
        currency: str,
        effective_date: str,
        actor_user_id: str,
        auth_channel: str,
        memo: str = "",
        idempotency_key: str | None = None,
        in_existing_transaction: bool = False,
    ) -> str:
        """Post P2P settlement: Dr 1100:<to_resident> / Cr 1100:<from_resident>."""
        if amount_cents <= 0:
            raise LedgerError("invalid_amount", "Peer settlement amount must be positive", 422)
        if from_resident_id == to_resident_id:
            raise LedgerError(
                "invalid_peer_settlement", "Payer and payee must be distinct residents", 422
            )

        def _execute() -> str:
            idem = idempotency_key or f"peer_settle:{uuid.uuid4().hex[:16]}"
            lines = [
                LedgerLineInput(
                    account_code=ACCT_RESIDENT_RECEIVABLES,
                    debit_cents=amount_cents,
                    resident_id=to_resident_id,
                    memo=memo or f"Peer settlement received from {from_resident_id}",
                ),
                LedgerLineInput(
                    account_code=ACCT_RESIDENT_RECEIVABLES,
                    credit_cents=amount_cents,
                    resident_id=from_resident_id,
                    memo=memo or f"Peer settlement paid to {to_resident_id}",
                ),
            ]
            return self._post_entry_in_tx(
                conn,
                house_id=house_id,
                entry_type="PEER_SETTLEMENT",
                currency=currency,
                effective_date=effective_date,
                created_by_ha_user_id=actor_user_id,
                auth_channel=auth_channel,
                memo=memo or f"P2P {from_resident_id} -> {to_resident_id}",
                idempotency_key=idem,
                lines=lines,
                audit_action="payment.peer_settlement_posted",
            )

        return str(self._run_in_tx(conn, in_existing_transaction, _execute))

    def post_consumable_purchase(
        self,
        conn: sqlite3.Connection,
        *,
        house_id: str = "default",
        consumable_id: str,
        bought_by_resident_id: str,
        amount_cents: int,
        currency: str,
        funding_source: str,
        effective_date: str,
        actor_user_id: str,
        auth_channel: str,
        participant_resident_ids: list[str] | None = None,
        memo: str = "",
        idempotency_key: str | None = None,
        in_existing_transaction: bool = False,
    ) -> str:
        """Post Bought-It consumable expense via equal_split or house_kitty."""
        if amount_cents <= 0:
            raise LedgerError("invalid_amount", "Consumable purchase must be positive", 422)

        def _execute() -> str:
            idem = idempotency_key or f"consumable:{consumable_id}:{uuid.uuid4().hex[:12]}"
            desc = memo or f"Consumable purchase ({consumable_id})"
            if funding_source == "house_kitty":
                lines = [
                    LedgerLineInput(
                        account_code=ACCT_EXPENSE_CONSUMABLES,
                        debit_cents=amount_cents,
                        memo=desc,
                    ),
                    LedgerLineInput(
                        account_code=ACCT_RESIDENT_RECEIVABLES,
                        credit_cents=amount_cents,
                        resident_id=bought_by_resident_id,
                        memo=f"Kitty reimbursement to {bought_by_resident_id}",
                    ),
                    LedgerLineInput(
                        account_code=ACCT_HOUSE_KITTY_RESERVE,
                        debit_cents=amount_cents,
                        memo=desc,
                    ),
                    LedgerLineInput(
                        account_code=ACCT_EXPENSE_ALLOCATION_RECOVERY,
                        credit_cents=amount_cents,
                        memo=desc,
                    ),
                ]
                return self._post_entry_in_tx(
                    conn,
                    house_id=house_id,
                    entry_type="KITTY_SPEND",
                    currency=currency,
                    effective_date=effective_date,
                    created_by_ha_user_id=actor_user_id,
                    auth_channel=auth_channel,
                    memo=desc,
                    idempotency_key=idem,
                    lines=lines,
                    audit_action="consumable.kitty_spend_posted",
                )

            # equal_split across active non-guest residents (or explicit participant_resident_ids)
            if participant_resident_ids:
                rids = sorted(set(participant_resident_ids))
            else:
                res_rows = conn.execute(
                    """
                    SELECT id FROM residents
                    WHERE house_id = ? AND is_active = 1 AND role IN ('admin', 'member')
                    ORDER BY id ASC;
                    """,
                    (house_id,),
                ).fetchall()
                rids = [str(r["id"]) for r in res_rows]
            if not rids:
                rids = [bought_by_resident_id]

            cent_debts = load_cent_debts(conn, house_id, currency)
            weights = {rid: 1 for rid in rids}
            shares_map, deltas_map = hamilton_allocate(amount_cents, weights, cent_debts)

            lines = [
                LedgerLineInput(
                    account_code=ACCT_EXPENSE_CONSUMABLES,
                    debit_cents=amount_cents,
                    memo=desc,
                ),
                LedgerLineInput(
                    account_code=ACCT_RESIDENT_RECEIVABLES,
                    credit_cents=amount_cents,
                    resident_id=bought_by_resident_id,
                    memo=f"Consumables fronted by {bought_by_resident_id}",
                ),
            ]
            extra_deltas: dict[str, int] = {}
            for rid in sorted(shares_map.keys()):
                if shares_map[rid] > 0:
                    lines.append(
                        LedgerLineInput(
                            account_code=ACCT_RESIDENT_RECEIVABLES,
                            debit_cents=shares_map[rid],
                            resident_id=rid,
                            cent_debt_delta_micro_units=deltas_map[rid],
                            memo=desc,
                        )
                    )
                elif deltas_map[rid] != 0:
                    extra_deltas[rid] = extra_deltas.get(rid, 0) + deltas_map[rid]
            lines.append(
                LedgerLineInput(
                    account_code=ACCT_EXPENSE_ALLOCATION_RECOVERY,
                    credit_cents=amount_cents,
                    memo=desc,
                )
            )
            return self._post_entry_in_tx(
                conn,
                house_id=house_id,
                entry_type="BILL_POST",
                currency=currency,
                effective_date=effective_date,
                created_by_ha_user_id=actor_user_id,
                auth_channel=auth_channel,
                memo=desc,
                idempotency_key=idem,
                lines=lines,
                audit_action="consumable.equal_split_posted",
                extra_cent_debt_deltas=extra_deltas,
            )

        return str(self._run_in_tx(conn, in_existing_transaction, _execute))

    def post_kitty_contribution(
        self,
        conn: sqlite3.Connection,
        *,
        house_id: str = "default",
        per_resident_cents: int,
        resident_ids: list[str],
        currency: str,
        effective_date: str,
        actor_user_id: str,
        auth_channel: str,
        memo: str = "",
        idempotency_key: str | None = None,
        in_existing_transaction: bool = False,
    ) -> str:
        """Assess pooled House Kitty contributions (Dr 1100:* / Cr 3020 + Dr 1020 / Cr 1100:* or assessment)."""
        if per_resident_cents <= 0 or not resident_ids:
            raise LedgerError(
                "invalid_kitty_contribution", "Positive amount and residents required", 422
            )

        def _execute() -> str:
            unique_rids = sorted(set(resident_ids))
            total_cents = per_resident_cents * len(unique_rids)
            idem = idempotency_key or f"kitty_contrib:{uuid.uuid4().hex[:16]}"
            lines: list[LedgerLineInput] = []
            for rid in unique_rids:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_RESIDENT_RECEIVABLES,
                        debit_cents=per_resident_cents,
                        resident_id=rid,
                        memo=memo or "House Kitty contribution assessment",
                    )
                )
            lines.append(
                LedgerLineInput(
                    account_code=ACCT_HOUSE_KITTY_RESERVE,
                    credit_cents=total_cents,
                    memo=memo or "House Kitty reserve top-up",
                )
            )
            # Also reflect cash/fund collected into 1020 when contributed directly
            lines.append(
                LedgerLineInput(
                    account_code=ACCT_HOUSE_KITTY_CASH,
                    debit_cents=total_cents,
                    memo=memo or "House Kitty cash top-up",
                )
            )
            for rid in unique_rids:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_RESIDENT_RECEIVABLES,
                        credit_cents=per_resident_cents,
                        resident_id=rid,
                        memo=memo or "House Kitty cash received",
                    )
                )

            return self._post_entry_in_tx(
                conn,
                house_id=house_id,
                entry_type="KITTY_CONTRIBUTION",
                currency=currency,
                effective_date=effective_date,
                created_by_ha_user_id=actor_user_id,
                auth_channel=auth_channel,
                memo=memo or "House Kitty contribution",
                idempotency_key=idem,
                lines=lines,
                audit_action="kitty.contribution_posted",
            )

        return str(self._run_in_tx(conn, in_existing_transaction, _execute))

    def post_kitty_spend(
        self,
        conn: sqlite3.Connection,
        *,
        house_id: str = "default",
        amount_cents: int,
        currency: str,
        description: str,
        funded_from: str,
        paid_by_resident_id: str | None = None,
        effective_date: str | None = None,
        actor_user_id: str,
        auth_channel: str,
        idempotency_key: str | None = None,
        in_existing_transaction: bool = False,
    ) -> str:
        """Record House Kitty spend (Dr 5090 / Cr 1020 or 1100:<payer> + Dr 3020 / Cr 4900)."""
        if amount_cents <= 0:
            raise LedgerError("invalid_amount", "Kitty spend amount must be positive", 422)
        if funded_from == "resident_reimbursement" and not paid_by_resident_id:
            raise LedgerError(
                "missing_payer",
                "paid_by_resident_id is required when funded_from='resident_reimbursement'",
                422,
            )

        def _execute() -> str:
            idem = idempotency_key or f"kitty_spend:{uuid.uuid4().hex[:16]}"
            eff_date = effective_date or _today_iso()
            credit_line = (
                LedgerLineInput(
                    account_code=ACCT_RESIDENT_RECEIVABLES,
                    credit_cents=amount_cents,
                    resident_id=paid_by_resident_id,
                    memo=f"Kitty reimbursement: {description}",
                )
                if funded_from == "resident_reimbursement"
                else LedgerLineInput(
                    account_code=ACCT_HOUSE_KITTY_CASH,
                    credit_cents=amount_cents,
                    memo=f"Kitty cash spend: {description}",
                )
            )
            lines = [
                LedgerLineInput(
                    account_code=ACCT_EXPENSE_CONSUMABLES,
                    debit_cents=amount_cents,
                    memo=description,
                ),
                credit_line,
                LedgerLineInput(
                    account_code=ACCT_HOUSE_KITTY_RESERVE,
                    debit_cents=amount_cents,
                    memo=description,
                ),
                LedgerLineInput(
                    account_code=ACCT_EXPENSE_ALLOCATION_RECOVERY,
                    credit_cents=amount_cents,
                    memo=description,
                ),
            ]
            return self._post_entry_in_tx(
                conn,
                house_id=house_id,
                entry_type="KITTY_SPEND",
                currency=currency,
                effective_date=eff_date,
                created_by_ha_user_id=actor_user_id,
                auth_channel=auth_channel,
                memo=description,
                idempotency_key=idem,
                lines=lines,
                audit_action="kitty.spend_posted",
            )

        return str(self._run_in_tx(conn, in_existing_transaction, _execute))

    def post_move_out_settlement(
        self,
        conn: sqlite3.Connection,
        *,
        settlement_id: str,
        resident_id: str,
        house_id: str = "default",
        currency: str,
        effective_date: str,
        prorated_final_rent_cents: int,
        prepaid_rent_refund_cents: int,
        accrued_utility_cents: int,
        holdback_buffer_cents: int,
        kitty_refund_cents: int,
        cash_bond_refund_cents: int,
        bond_deductions_cents: int = 0,
        settlement_mode: str,
        net_cash_to_resident_cents: int,
        actor_user_id: str,
        auth_channel: str,
        idempotency_key: str | None = None,
        in_existing_transaction: bool = False,
    ) -> str:
        """Seal ledger entries for Move-Out Final Settlement (rent, utilities/holdback, bond, kitty, cash)."""

        def _execute() -> str:
            lines: list[LedgerLineInput] = []

            if prorated_final_rent_cents > 0:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_EXPENSE_RENT,
                        debit_cents=prorated_final_rent_cents,
                        memo="Final prorated rent expense",
                    )
                )
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_LANDLORD_PAYABLE_RENT,
                        credit_cents=prorated_final_rent_cents,
                        memo="Final prorated rent payable to landlord",
                    )
                )
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_RESIDENT_RECEIVABLES,
                        debit_cents=prorated_final_rent_cents,
                        resident_id=resident_id,
                        memo="Final prorated rent charge",
                    )
                )
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_EXPENSE_ALLOCATION_RECOVERY,
                        credit_cents=prorated_final_rent_cents,
                        memo="Final rent recovery",
                    )
                )

            if prepaid_rent_refund_cents > 0:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_PREPAID_RENT,
                        debit_cents=prepaid_rent_refund_cents,
                        resident_id=resident_id,
                        memo="Apply prepaid rent balance",
                    )
                )
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_RESIDENT_RECEIVABLES,
                        credit_cents=prepaid_rent_refund_cents,
                        resident_id=resident_id,
                        memo="Prepaid rent offset",
                    )
                )

            utility_total = accrued_utility_cents + holdback_buffer_cents
            if utility_total > 0:
                if settlement_mode == "holdback_and_trueup":
                    lines.append(
                        LedgerLineInput(
                            account_code=ACCT_RESIDENT_RECEIVABLES,
                            debit_cents=utility_total,
                            resident_id=resident_id,
                            memo="Accrued utility & true-up holdback",
                        )
                    )
                    lines.append(
                        LedgerLineInput(
                            account_code=ACCT_ACCRUED_UTILITY_HOLDBACK,
                            credit_cents=utility_total,
                            resident_id=resident_id,
                            memo="Utility holdback reserve (2400)",
                        )
                    )
                elif accrued_utility_cents > 0:
                    lines.append(
                        LedgerLineInput(
                            account_code=ACCT_EXPENSE_OTHER,
                            debit_cents=accrued_utility_cents,
                            memo="Final clean-break accrued utility expense",
                        )
                    )
                    lines.append(
                        LedgerLineInput(
                            account_code=ACCT_VENDOR_PAYABLES,
                            credit_cents=accrued_utility_cents,
                            memo="Accrued unbilled utilities payable",
                        )
                    )
                    lines.append(
                        LedgerLineInput(
                            account_code=ACCT_RESIDENT_RECEIVABLES,
                            debit_cents=accrued_utility_cents,
                            resident_id=resident_id,
                            memo="Final clean-break accrued utilities",
                        )
                    )
                    lines.append(
                        LedgerLineInput(
                            account_code=ACCT_EXPENSE_ALLOCATION_RECOVERY,
                            credit_cents=accrued_utility_cents,
                            memo="Clean-break utility recovery",
                        )
                    )

            if cash_bond_refund_cents > 0:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_SECURITY_BONDS_HELD,
                        debit_cents=cash_bond_refund_cents,
                        resident_id=resident_id,
                        memo="Release ring-fenced cash bond",
                    )
                )
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_RESIDENT_RECEIVABLES,
                        credit_cents=cash_bond_refund_cents,
                        resident_id=resident_id,
                        memo="Cash bond refund credit",
                    )
                )

            if bond_deductions_cents > 0:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_SECURITY_BONDS_HELD,
                        debit_cents=bond_deductions_cents,
                        resident_id=resident_id,
                        memo="Clear bond deductions from ring-fenced bond",
                    )
                )
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_EXPENSE_ALLOCATION_RECOVERY,
                        credit_cents=bond_deductions_cents,
                        memo="Bond deduction expense recovery",
                    )
                )
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_EXPENSE_MAINTENANCE,
                        debit_cents=bond_deductions_cents,
                        memo="Move-out bond deduction maintenance/cleaning",
                    )
                )
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_VENDOR_PAYABLES,
                        credit_cents=bond_deductions_cents,
                        memo="Move-out bond deduction payable",
                    )
                )

            if kitty_refund_cents > 0:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_HOUSE_KITTY_RESERVE,
                        debit_cents=kitty_refund_cents,
                        memo="Pro-rata kitty refund",
                    )
                )
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_RESIDENT_RECEIVABLES,
                        credit_cents=kitty_refund_cents,
                        resident_id=resident_id,
                        memo="Kitty refund credit",
                    )
                )

            # Net final cash settlement clears 1100:<resident_id> against 1010 House Bank
            if net_cash_to_resident_cents > 0:
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_RESIDENT_RECEIVABLES,
                        debit_cents=net_cash_to_resident_cents,
                        resident_id=resident_id,
                        memo="Final net cash payout to resident",
                    )
                )
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_HOUSE_BANK,
                        credit_cents=net_cash_to_resident_cents,
                        memo="Move-out settlement payout",
                    )
                )
            elif net_cash_to_resident_cents < 0:
                amt = abs(net_cash_to_resident_cents)
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_HOUSE_BANK,
                        debit_cents=amt,
                        memo="Move-out settlement receipt",
                    )
                )
                lines.append(
                    LedgerLineInput(
                        account_code=ACCT_RESIDENT_RECEIVABLES,
                        credit_cents=amt,
                        resident_id=resident_id,
                        memo="Final net cash received from resident",
                    )
                )

            if not lines:
                return ""

            entry_type = (
                "HOLDBACK_RESERVE" if settlement_mode == "holdback_and_trueup" else "BOND_REFUND"
            )
            return self._post_entry_in_tx(
                conn,
                house_id=house_id,
                entry_type=entry_type,
                currency=currency,
                effective_date=effective_date,
                created_by_ha_user_id=actor_user_id,
                auth_channel=auth_channel,
                memo=f"Move-out settlement {settlement_id} for {resident_id}",
                idempotency_key=idempotency_key or f"settlement:{settlement_id}",
                lines=lines,
                audit_action="settlement.finalized",
            )

        return str(self._run_in_tx(conn, in_existing_transaction, _execute))

    def get_resident_balances(
        self,
        conn: sqlite3.Connection,
        house_id: str = "default",
    ) -> dict[str, int]:
        """Return operational 1100 receivable balance per resident_id (positive = owes house)."""
        res_rows = conn.execute(
            "SELECT id FROM residents WHERE house_id = ? ORDER BY id ASC;",
            (house_id,),
        ).fetchall()
        balances: dict[str, int] = {str(r["id"]): 0 for r in res_rows}
        bal_rows = conn.execute(
            """
            SELECT ll.resident_id,
                   COALESCE(SUM(ll.debit_cents), 0) - COALESCE(SUM(ll.credit_cents), 0) AS bal
            FROM ledger_lines ll
            JOIN journal_entries je ON je.id = ll.journal_entry_id
            WHERE je.house_id = ? AND je.is_posted = 1
              AND ll.account_code = ? AND ll.resident_id IS NOT NULL
            GROUP BY ll.resident_id;
            """,
            (house_id, ACCT_RESIDENT_RECEIVABLES),
        ).fetchall()
        for r in bal_rows:
            balances[str(r["resident_id"])] = int(r["bal"])
        return balances

    def get_account_balance(
        self,
        conn: sqlite3.Connection,
        *,
        house_id: str = "default",
        account_code: str,
        resident_id: str | None = None,
        vendor_id: str | None = None,
        normal_balance: str = "DEBIT",
    ) -> int:
        clauses = ["je.house_id = ?", "je.is_posted = 1", "ll.account_code = ?"]
        params: list[Any] = [house_id, account_code]
        if resident_id is not None:
            clauses.append("ll.resident_id = ?")
            params.append(resident_id)
        if vendor_id is not None:
            clauses.append("ll.vendor_id = ?")
            params.append(vendor_id)
        where_sql = " AND ".join(clauses)
        row = conn.execute(
            f"""
            SELECT COALESCE(SUM(ll.debit_cents), 0) AS dr,
                   COALESCE(SUM(ll.credit_cents), 0) AS cr
            FROM ledger_lines ll
            JOIN journal_entries je ON je.id = ll.journal_entry_id
            WHERE {where_sql};
            """,
            tuple(params),
        ).fetchone()
        dr = int(row["dr"]) if row is not None else 0
        cr = int(row["cr"]) if row is not None else 0
        return (dr - cr) if normal_balance == "DEBIT" else (cr - dr)

    def get_ledger_summary(
        self,
        conn: sqlite3.Connection,
        house_id: str = "default",
    ) -> dict[str, Any]:
        """Compute full LedgerBalancesResponse payload (excluding mixed personal balances)."""
        hs = conn.execute(
            "SELECT default_currency, kitty_low_threshold_cents FROM house_settings WHERE house_id = ?;",
            (house_id,),
        ).fetchone()
        base_currency = str(hs["default_currency"]) if hs is not None else "AUD"
        low_thresh = int(hs["kitty_low_threshold_cents"]) if hs is not None else 2000

        house_pool = self.get_account_balance(
            conn, house_id=house_id, account_code=ACCT_HOUSE_BANK, normal_balance="DEBIT"
        )
        kitty_cash = self.get_account_balance(
            conn, house_id=house_id, account_code=ACCT_HOUSE_KITTY_CASH, normal_balance="DEBIT"
        )
        kitty_reserve = self.get_account_balance(
            conn, house_id=house_id, account_code=ACCT_HOUSE_KITTY_RESERVE, normal_balance="CREDIT"
        )
        house_kitty_cents = kitty_reserve if kitty_reserve != 0 else kitty_cash
        unpaid_vendors = max(
            0,
            self.get_account_balance(
                conn, house_id=house_id, account_code=ACCT_VENDOR_PAYABLES, normal_balance="CREDIT"
            ),
        )

        # Multi-currency breakdown from sealed journal entries
        cur_rows = conn.execute(
            """
            SELECT DISTINCT currency FROM journal_entries
            WHERE house_id = ? AND is_posted = 1;
            """,
            (house_id,),
        ).fetchall()
        currencies = sorted({base_currency} | {str(r["currency"]) for r in cur_rows})
        balances_by_currency: list[dict[str, Any]] = []
        for cur in currencies:
            row_cur = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN ll.account_code = '1010' THEN ll.debit_cents - ll.credit_cents ELSE 0 END), 0) AS pool,
                    COALESCE(SUM(CASE WHEN ll.account_code = '2010' THEN ll.credit_cents - ll.debit_cents ELSE 0 END), 0) AS vp
                FROM ledger_lines ll
                JOIN journal_entries je ON je.id = ll.journal_entry_id
                WHERE je.house_id = ? AND je.is_posted = 1 AND je.currency = ?;
                """,
                (house_id, cur),
            ).fetchone()
            fx_row = conn.execute(
                """
                SELECT fx_numerator, fx_denominator
                FROM journal_entries
                WHERE house_id = ? AND is_posted = 1 AND currency = ?
                ORDER BY effective_date DESC, entry_number DESC
                LIMIT 1;
                """,
                (house_id, cur),
            ).fetchone()
            c_pool = int(row_cur["pool"]) if row_cur is not None else 0
            c_vp = max(0, int(row_cur["vp"]) if row_cur is not None else 0)
            fn = int(fx_row["fx_numerator"]) if fx_row is not None else 1
            fd = int(fx_row["fx_denominator"]) if fx_row is not None else 1
            base_eq = (
                c_pool
                if cur == base_currency
                else convert_to_base_cents(c_pool, fx_numerator=fn, fx_denominator=fd)
            )
            balances_by_currency.append(
                {
                    "currency": cur,
                    "virtual_house_pool_cents": c_pool,
                    "total_unpaid_vendor_payables_cents": c_vp,
                    "base_equivalent_cents": base_eq,
                }
            )

        res_rows = conn.execute(
            "SELECT id, display_name FROM residents WHERE house_id = ? ORDER BY display_name ASC;",
            (house_id,),
        ).fetchall()
        debts = load_cent_debts(conn, house_id, base_currency)
        op_bals = self.get_resident_balances(conn, house_id)

        # Ring-fenced balances (2200, 2300, 2400)
        rf_rows = conn.execute(
            """
            SELECT ll.resident_id, ll.account_code,
                   COALESCE(SUM(ll.credit_cents), 0) - COALESCE(SUM(ll.debit_cents), 0) AS bal
            FROM ledger_lines ll
            JOIN journal_entries je ON je.id = ll.journal_entry_id
            WHERE je.house_id = ? AND je.is_posted = 1
              AND ll.resident_id IS NOT NULL
              AND ll.account_code IN ('2200', '2300', '2400')
            GROUP BY ll.resident_id, ll.account_code;
            """,
            (house_id,),
        ).fetchall()
        rf_map: dict[tuple[str, str], int] = {
            (str(r["resident_id"]), str(r["account_code"])): max(0, int(r["bal"])) for r in rf_rows
        }

        # Include occupancy bond/prepaid if not yet logged via 2200/2300 journal lines
        occ_rows = conn.execute(
            """
            SELECT resident_id,
                   COALESCE(SUM(bond_amount_cents), 0) AS bond_amt,
                   COALESCE(SUM(prepaid_rent_cents), 0) AS prepaid_amt
            FROM occupancies
            WHERE house_id = ? AND move_out_date IS NULL
            GROUP BY resident_id;
            """,
            (house_id,),
        ).fetchall()
        occ_map = {str(r["resident_id"]): r for r in occ_rows}

        residents_out: list[dict[str, Any]] = []
        for rr in res_rows:
            rid = str(rr["id"])
            bond_2200 = rf_map.get((rid, ACCT_SECURITY_BONDS_HELD), 0)
            prepaid_2300 = rf_map.get((rid, ACCT_PREPAID_RENT), 0)
            holdback_2400 = rf_map.get((rid, ACCT_ACCRUED_UTILITY_HOLDBACK), 0)
            occ_r = occ_map.get(rid)
            if bond_2200 == 0 and occ_r is not None:
                bond_2200 = int(occ_r["bond_amt"])
            if prepaid_2300 == 0 and occ_r is not None:
                prepaid_2300 = int(occ_r["prepaid_amt"])

            residents_out.append(
                {
                    "resident_id": rid,
                    "display_name": str(rr["display_name"]),
                    "operational_receivable_cents": op_bals.get(rid, 0),
                    "bond_held_cents": max(0, bond_2200),
                    "prepaid_rent_cents": max(0, prepaid_2300),
                    "holdback_cents": max(0, holdback_2400),
                    "cent_debt_micro_units": debts.get(rid, 0),
                }
            )

        return {
            "currency": base_currency,
            "virtual_house_pool_cents": house_pool,
            "house_kitty_cents": house_kitty_cents,
            "kitty_low": house_kitty_cents < low_thresh,
            "total_unpaid_vendor_payables_cents": unpaid_vendors,
            "balances_by_currency": balances_by_currency,
            "residents": residents_out,
        }
