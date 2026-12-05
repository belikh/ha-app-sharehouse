"""Tests for M4 +/-72h/+/-3d upgrade engine, quarantine RBAC, split-debits, rules, reconciliation & cashflow."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, date, datetime
from typing import Any

from fastapi.testclient import TestClient

from sharehouse.banking.bus import ingest_bank_events
from sharehouse.banking.dedup import compute_api_dedup_hash, compute_mobile_push_dedup_hash
from sharehouse.banking.reconciler import (
    OpenCharge,
    confirm_reconciliation,
    match_lump_sum,
    parse_npp_memo,
)
from sharehouse.banking.upgrade_engine import match_cross_source_upgrades
from sharehouse.db.engine import begin_immediate

OWNER_HEADERS = {
    "X-Remote-User-Id": "ha-owner-1",
    "X-Ingress-Path": "/api/hassio_ingress/abcdefgh12345678",
}
MEMBER_HEADERS = {
    "X-Remote-User-Id": "ha-member-1",
    "X-Ingress-Path": "/api/hassio_ingress/abcdefgh12345678",
}


def _setup_house_with_residents(bundle: dict[str, Any]) -> tuple[TestClient, str, str]:
    ingress = TestClient(bundle["ingress_app"], client=("172.30.32.2", 50000))
    r = ingress.post(
        "/api/v1/auth/bootstrap",
        headers=OWNER_HEADERS,
        json={
            "house_name": "42 Maple St",
            "default_currency": "AUD",
            "timezone": "Australia/Sydney",
            "vacancy_policy": "absorb_by_active",
        },
    )
    assert r.status_code == 201
    owner_id = r.json()["resident_id"]

    registry = bundle["registry"]
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, ha_user_id, display_name, full_name,
                bank_sender_aliases_json, payid_type, payid_value,
                role, is_active, created_at, updated_at
            ) VALUES (
                'res_alice', 'default', 'ha-member-1', 'Alice', 'Alice Smith',
                '["ALICE SMITH", "A J SMITH"]', 'email', 'alice.smith@example.com',
                'member', 1, ?, ?
            );
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, ha_user_id, display_name, full_name,
                role, is_active, created_at, updated_at
            ) VALUES (
                'res_admin2', 'default', 'ha-unlinked-1', 'Second Admin', 'Admin Two',
                'admin', 1, ?, ?
            );
            """,
            (now_iso, now_iso),
        )
    return ingress, owner_id, "res_alice"


# ---------------------------------------------------------------------------
# 1. Global 1-to-1 Bipartite +/-72h / +/-3d Upgrade Engine & Symmetric Ambiguity
# ---------------------------------------------------------------------------


def test_upgrade_engine_windows_and_symmetric_ambiguity() -> None:
    # Strict +/-72h boundary for intra-day sources
    tent = {
        "event_id": "t-1",
        "source_adapter": "email_alert",
        "trust_level": "verified_dkim_email",
        "status": "PENDING_TENTATIVE",
        "account_id": "acct_1",
        "direction": "credit",
        "amount_cents": 11250,
        "currency": "AUD",
        "occurred_at": "2026-04-01T00:00:00Z",
        "counterparty_name": "BOB CHEN",
        "description": "Osko SH-2026-04-ELEC",
        "osko_reference": "SH-2026-04-ELEC",
    }
    auth_exact_72h = {
        "event_id": "a-1",
        "source_adapter": "up_api",
        "trust_level": "authoritative_api",
        "status": "SETTLED",
        "account_id": "acct_1",
        "direction": "credit",
        "amount_cents": 11250,
        "currency": "AUD",
        "occurred_at": "2026-04-04T00:00:00Z",  # exact 72h 0m 0s
        "counterparty_name": "BOB CHEN",
        "description": "SH-2026-04-ELEC",
        "osko_reference": "SH-2026-04-ELEC",
    }
    upgrades, ambig = match_cross_source_upgrades([auth_exact_72h], [tent])
    assert len(upgrades) == 1 and not ambig

    auth_over_72h = dict(auth_exact_72h, occurred_at="2026-04-04T00:00:01Z")
    upgrades2, _ = match_cross_source_upgrades([auth_over_72h], [tent])
    assert upgrades2 == []

    # Date-only CSV uses local calendar day in Australia/Sydney (+10:00)
    tent_late_utc = dict(tent, occurred_at="2026-04-01T14:30:00Z")  # 2026-04-02 00:30 AEST
    csv_3d = dict(
        auth_exact_72h,
        source_adapter="csv_import",
        trust_level="authoritative_file",
        occurred_at="2026-04-05T00:00:00Z",  # |Apr 5 - Apr 2| = 3 local days
    )
    up_csv, _ = match_cross_source_upgrades(
        [csv_3d], [tent_late_utc], house_timezone="Australia/Sydney"
    )
    assert len(up_csv) == 1

    # Symmetric ambiguity protection: 1 generic "Rent" email vs Alice & Bob $250
    generic_tent = {
        "event_id": "t-gen",
        "source_adapter": "email_alert",
        "trust_level": "verified_dkim_email",
        "status": "PENDING_TENTATIVE",
        "account_id": "acct_1",
        "direction": "credit",
        "amount_cents": 25000,
        "currency": "AUD",
        "occurred_at": "2026-04-01T00:00:00Z",
        "counterparty_name": None,
        "description": "Rent",
        "osko_reference": None,
    }
    a_alice = {
        "event_id": "a-alice",
        "source_adapter": "csv_import",
        "trust_level": "authoritative_file",
        "status": "SETTLED",
        "account_id": "acct_1",
        "direction": "credit",
        "amount_cents": 25000,
        "currency": "AUD",
        "occurred_at": "2026-04-01T00:00:00Z",
        "counterparty_name": "ALICE",
        "description": "Rent",
    }
    a_bob = dict(a_alice, event_id="a-bob", counterparty_name="BOB")
    up_amb, amb_list = match_cross_source_upgrades([a_alice, a_bob], [generic_tent])
    assert up_amb == []
    assert any(ev_id == "t-gen" for ev_id, _ in amb_list)


# ---------------------------------------------------------------------------
# 2. Mixed-Account Privacy Quarantine, RBAC, Splits & Downgrade Trigger
# ---------------------------------------------------------------------------


def test_quarantine_isolation_rbac_splits_and_downgrade_trigger(
    runtime_bundle: dict[str, Any],
) -> None:
    ingress, owner_id, _alice_id = _setup_house_with_residents(runtime_bundle)
    registry = runtime_bundle["registry"]

    # Create MIXED_PERSONAL connection
    conn_resp = ingress.post(
        "/api/v1/banking/connections",
        headers=OWNER_HEADERS,
        json={
            "source_adapter": "up_api",
            "institution_name": "Up Bank",
            "label": "Personal Mixed",
            "default_account_mode": "MIXED_PERSONAL",
        },
    )
    assert conn_resp.status_code == 201
    acct_id = conn_resp.json()["accounts"][0]["id"]

    ev_personal_id = str(uuid.uuid4())
    ev_shared_id = str(uuid.uuid4())
    ev_tent_id = str(uuid.uuid4())

    with registry.db.raw_connection() as conn, begin_immediate(conn):
        ingest_bank_events(
            conn,
            [
                {
                    "schema_version": "1.0.0",
                    "event_id": ev_personal_id,
                    "external_tx_id": "up-bun-1",
                    "dedup_hash": compute_api_dedup_hash("up_api", acct_id, "up-bun-1"),
                    "source_adapter": "up_api",
                    "trust_level": "authoritative_api",
                    "status": "SETTLED",
                    "account_id": acct_id,
                    "direction": "debit",
                    "amount_cents": 12000,
                    "currency": "AUD",
                    "occurred_at": "2026-04-10T01:00:00Z",
                    "settled_at": "2026-04-10T02:00:00Z",
                    "running_balance_cents": 500000,
                    "counterparty_name": "Bunnings",
                    "description": "Bunnings Warehouse",
                    "payment_rail": "card",
                    "bpay_biller_code": None,
                    "bpay_crn": None,
                    "osko_reference": None,
                    "visibility_scope": "SHARED_HOUSE",  # Must fail-closed to PRIVATE_QUARANTINE on MIXED_PERSONAL
                    "raw_text": "SENSITIVE RAW TEXT",
                    "source_metadata": {"secret_card": "4242"},
                },
                {
                    "schema_version": "1.0.0",
                    "event_id": ev_shared_id,
                    "external_tx_id": "up-shared-1",
                    "dedup_hash": compute_api_dedup_hash("up_api", acct_id, "up-shared-1"),
                    "source_adapter": "up_api",
                    "trust_level": "authoritative_api",
                    "status": "SETTLED",
                    "account_id": acct_id,
                    "direction": "debit",
                    "amount_cents": 8000,
                    "currency": "AUD",
                    "occurred_at": "2026-04-11T01:00:00Z",
                    "settled_at": "2026-04-11T02:00:00Z",
                    "running_balance_cents": 492000,
                    "counterparty_name": "Aussie Broadband",
                    "description": "Internet",
                    "payment_rail": "card",
                    "bpay_biller_code": None,
                    "bpay_crn": None,
                    "osko_reference": None,
                    "visibility_scope": "PRIVATE_QUARANTINE",
                    "raw_text": "ADMIN ONLY RAW",
                    "source_metadata": {"card": "9999"},
                },
                {
                    "schema_version": "1.0.0",
                    "event_id": ev_tent_id,
                    "external_tx_id": None,
                    "dedup_hash": compute_mobile_push_dedup_hash(
                        "android_notification",
                        acct_id,
                        "2026-04-12T01:00:00Z",
                        "debit",
                        5000,
                        "Push item",
                    ),
                    "source_adapter": "android_notification",
                    "trust_level": "tentative_push",
                    "status": "PENDING_TENTATIVE",
                    "account_id": acct_id,
                    "direction": "debit",
                    "amount_cents": 5000,
                    "currency": "AUD",
                    "occurred_at": "2026-04-12T01:00:00Z",
                    "settled_at": None,
                    "running_balance_cents": None,
                    "counterparty_name": None,
                    "description": "Push item",
                    "payment_rail": "unknown",
                    "bpay_biller_code": None,
                    "bpay_crn": None,
                    "osko_reference": None,
                    "visibility_scope": "PRIVATE_QUARANTINE",
                },
            ],
            auto_reconcile=False,
        )

    # Member & non-owner admin CANNOT view quarantine (403)
    assert ingress.get("/api/v1/banking/quarantine", headers=MEMBER_HEADERS).status_code == 403
    non_owner_admin_hdr = {
        "X-Remote-User-Id": "ha-unlinked-1",
        "X-Ingress-Path": "/api/hassio_ingress/abcdefgh12345678",
    }
    assert (
        ingress.get(
            f"/api/v1/banking/quarantine?account_id={acct_id}", headers=non_owner_admin_hdr
        ).status_code
        == 403
    )

    # Cannot promote tentative_push -> 409 Conflict
    r_tent = ingress.post(
        f"/api/v1/banking/quarantine/{ev_tent_id}/promote",
        headers=OWNER_HEADERS,
        json={},
    )
    assert r_tent.status_code == 409

    # Promote ev_shared_id to SHARED_HOUSE
    r_prom = ingress.post(
        f"/api/v1/banking/quarantine/{ev_shared_id}/promote",
        headers=OWNER_HEADERS,
        json={"memo": "Shared NBN"},
    )
    assert r_prom.status_code == 200
    assert r_prom.json()["visibility_scope"] == "SHARED_HOUSE"

    # Member sees ONLY SHARED_HOUSE rows and mixed-account fields are stripped
    tx_member = ingress.get("/api/v1/banking/transactions", headers=MEMBER_HEADERS)
    assert tx_member.status_code == 200
    items = tx_member.json()["items"]
    assert len(items) == 1
    assert items[0]["event_id"] == ev_shared_id
    assert items[0]["running_balance_cents"] is None
    assert items[0]["raw_text"] is None
    assert items[0]["source_metadata"] is None

    # Partial split-debit promotion: $120 Bunnings -> $35 SHARED_HOUSE + $85 PRIVATE_QUARANTINE
    split_resp = ingress.post(
        f"/api/v1/banking/quarantine/{ev_personal_id}/promote",
        headers=OWNER_HEADERS,
        json={
            "splits": [
                {
                    "split_label": "Shared house lightbulbs",
                    "amount_cents": 3500,
                    "visibility_scope": "SHARED_HOUSE",
                },
                {
                    "split_label": "Personal power tool",
                    "amount_cents": 8500,
                    "visibility_scope": "PRIVATE_QUARANTINE",
                },
            ]
        },
    )
    assert split_resp.status_code == 200
    assert (
        split_resp.json()["visibility_scope"] == "PRIVATE_QUARANTINE"
    )  # Parent stays quarantined!

    # Member sees ONLY the $35.00 SHARED_HOUSE child split
    mem_splits = ingress.get("/api/v1/banking/transactions/splits", headers=MEMBER_HEADERS)
    assert mem_splits.status_code == 200
    assert len(mem_splits.json()) == 1
    assert mem_splits.json()[0]["amount_cents"] == 3500
    assert mem_splits.json()[0]["split_label"] == "Shared house lightbulbs"

    # Downgrade trigger test: DEDICATED_HOUSE -> MIXED_PERSONAL re-quarantines unconfirmed verified_dkim_email
    ingress.patch(
        f"/api/v1/banking/accounts/{acct_id}",
        headers=OWNER_HEADERS,
        json={"account_mode": "DEDICATED_HOUSE"},
    )
    dkim_id = str(uuid.uuid4())
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        ingest_bank_events(
            conn,
            [
                {
                    "schema_version": "1.0.0",
                    "event_id": dkim_id,
                    "external_tx_id": None,
                    "dedup_hash": compute_api_dedup_hash("email_alert", acct_id, "dkim-1"),
                    "source_adapter": "email_alert",
                    "trust_level": "verified_dkim_email",
                    "status": "PENDING_TENTATIVE",
                    "account_id": acct_id,
                    "direction": "credit",
                    "amount_cents": 5000,
                    "currency": "AUD",
                    "occurred_at": "2026-04-13T00:00:00Z",
                    "settled_at": None,
                    "running_balance_cents": None,
                    "counterparty_name": "Someone",
                    "description": "Westpac alert",
                    "payment_rail": "npp_osko",
                    "bpay_biller_code": None,
                    "bpay_crn": None,
                    "osko_reference": None,
                    "visibility_scope": "SHARED_HOUSE",
                }
            ],
            auto_reconcile=False,
        )
    # Downgrade back to MIXED_PERSONAL -> trigger resets dkim_id to PRIVATE_QUARANTINE
    patch_resp = ingress.patch(
        f"/api/v1/banking/accounts/{acct_id}",
        headers=OWNER_HEADERS,
        json={"account_mode": "MIXED_PERSONAL"},
    )
    assert patch_resp.status_code == 200
    with registry.db.raw_connection() as conn:
        scope = conn.execute(
            "SELECT visibility_scope FROM bank_transactions WHERE event_id = ?;", (dkim_id,)
        ).fetchone()
        assert scope is not None and scope["visibility_scope"] == "PRIVATE_QUARANTINE"


# ---------------------------------------------------------------------------
# 3. Linear-Time Rules Engine (ReDoS rejection, dry-run, apply)
# ---------------------------------------------------------------------------


def test_rules_engine_redos_rejection_and_apply(runtime_bundle: dict[str, Any]) -> None:
    ingress, _owner_id, _ = _setup_house_with_residents(runtime_bundle)
    conn_resp = ingress.post(
        "/api/v1/banking/connections",
        headers=OWNER_HEADERS,
        json={
            "source_adapter": "csv_import",
            "institution_name": "CBA",
            "label": "Rules Acct",
            "default_account_mode": "MIXED_PERSONAL",
        },
    )
    acct_id = conn_resp.json()["accounts"][0]["id"]

    # Reject ReDoS nested quantifier
    bad_rule = ingress.post(
        "/api/v1/banking/rules",
        headers=OWNER_HEADERS,
        json={
            "name": "Evil ReDoS",
            "match_regex": "(a+)+b",
            "action_type": "auto_promote_shared",
        },
    )
    assert bad_rule.status_code == 400

    good_rule = ingress.post(
        "/api/v1/banking/rules",
        headers=OWNER_HEADERS,
        json={
            "name": "Auto Promote Aussie Broadband",
            "match_regex": r"aussie\s+broadband",
            "match_direction": "debit",
            "action_type": "auto_promote_shared",
        },
    )
    assert good_rule.status_code == 201
    rule_id = good_rule.json()["id"]

    ev_id = str(uuid.uuid4())
    with runtime_bundle["registry"].db.raw_connection() as conn, begin_immediate(conn):
        ingest_bank_events(
            conn,
            [
                {
                    "schema_version": "1.0.0",
                    "event_id": ev_id,
                    "external_tx_id": None,
                    "dedup_hash": compute_api_dedup_hash("csv_import", acct_id, "r-1"),
                    "source_adapter": "csv_import",
                    "trust_level": "authoritative_file",
                    "status": "SETTLED",
                    "account_id": acct_id,
                    "direction": "debit",
                    "amount_cents": 7900,
                    "currency": "AUD",
                    "occurred_at": "2026-04-05T00:00:00Z",
                    "settled_at": "2026-04-05T00:00:00Z",
                    "running_balance_cents": None,
                    "counterparty_name": "Aussie Broadband",
                    "description": "Direct Debit Aussie Broadband",
                    "payment_rail": "becs_direct_debit",
                    "bpay_biller_code": None,
                    "bpay_crn": None,
                    "osko_reference": None,
                    "visibility_scope": "PRIVATE_QUARANTINE",
                }
            ],
            auto_reconcile=False,
        )

    # Note: auto-apply already promoted on ingest; create a second rule/tx after to test dry-run + manual apply
    dry = ingress.post(f"/api/v1/banking/rules/{rule_id}/dry-run", headers=OWNER_HEADERS)
    assert dry.status_code == 200
    with runtime_bundle["registry"].db.raw_connection() as conn:
        row = conn.execute(
            "SELECT visibility_scope FROM bank_transactions WHERE event_id = ?;", (ev_id,)
        ).fetchone()
        assert row is not None and row["visibility_scope"] == "SHARED_HOUSE"


# ---------------------------------------------------------------------------
# 4. NPP/Osko Memo, Subset-Sum Lump Sum, BPAY/Arrears & Double-Entry Proof
# ---------------------------------------------------------------------------


def test_npp_memo_subset_sum_lump_sum_and_arrears(runtime_bundle: dict[str, Any]) -> None:
    # 280-char NPP memo + 18-char BECS truncation
    parsed_multi = parse_npp_memo("SH-2026-04-RENT SH-2026-04-ELEC SH-2026-04-NET")
    assert parsed_multi.categories == frozenset({"rent", "electricity", "internet"})

    parsed_becs = parse_npp_memo("SH-2026-04-ELECTRI")  # exact 18 chars
    assert len("SH-2026-04-ELECTRI") == 18
    assert parsed_becs.becs_truncated is True
    assert "electricity" in parsed_becs.categories

    # Worked numerical proof from docs/07 §5.5: $422.82 owed, $423.00 paid -> +18c credit
    charges = [
        OpenCharge("chg_rent_apr", "rent", date(2026, 4, 1), 35000, "bill_rent"),
        OpenCharge("chg_elec_apr", "electricity", date(2026, 4, 5), 4782, "bill_elec"),
        OpenCharge("chg_net_apr", "internet", date(2026, 4, 7), 2500, "bill_net"),
    ]
    res = match_lump_sum(42300, charges, memo_categories={"rent", "electricity", "internet"})
    assert res["outcome"] == "AUTO_MATCH_OVERPAYMENT"
    assert res["overpayment_credit_cents"] == 18
    assert len(res["charges"]) == 3

    # Contradictory memo guard: [NET] vs {water: 2500} -> AMBIGUOUS_HITL
    contradict = match_lump_sum(
        2500,
        [
            OpenCharge("c_wtr", "water", date(2026, 4, 1), 2500),
            OpenCharge("c_net", "internet", date(2026, 4, 1), 3000),
        ],
        memo_categories={"internet"},
    )
    assert contradict["outcome"] == "AMBIGUOUS_HITL"

    # > max_charges (21) -> AMBIGUOUS_HITL (zero silent slicing)
    too_many = [OpenCharge(f"c_{i}", "other", date(2026, 4, 1), 1000) for i in range(21)]
    assert match_lump_sum(1000, too_many)["outcome"] == "AMBIGUOUS_HITL"

    # End-to-end DB reconciliation: Resident Lump-Sum Inflow + BPAY Outflow + Arrears Case C guard
    ingress, _owner_id, alice_id = _setup_house_with_residents(runtime_bundle)
    conn_resp = ingress.post(
        "/api/v1/banking/connections",
        headers=OWNER_HEADERS,
        json={
            "source_adapter": "banksync",
            "institution_name": "CommBank",
            "label": "House Operating",
            "default_account_mode": "DEDICATED_HOUSE",
        },
    )
    acct_id = conn_resp.json()["accounts"][0]["id"]

    registry = runtime_bundle["registry"]
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        # Seed vendor + 3 bills + 3 open splits for Alice ($350.00 + $47.82 + $25.00)
        conn.execute(
            """
            INSERT INTO vendor_profiles (
                id, house_id, vendor_slug, vendor_name, category,
                bpay_biller_code, bpay_crn_type, expected_bpay_crn,
                created_at, updated_at
            ) VALUES (
                'vp_origin', 'default', 'origin-energy', 'Origin Energy', 'electricity',
                '12345', 'fixed', '100048291048', ?, ?
            );
            """,
            (now_iso, now_iso),
        )
        for bid, cat, amt, biller, crn in (
            ("bill_rent_apr", "rent", 35000, None, None),
            ("bill_elec_apr", "electricity", 4782, "12345", "100048291048"),
            ("bill_net_apr", "internet", 2500, None, None),
        ):
            conn.execute(
                """
                INSERT INTO bills (
                    id, house_id, vendor_id, vendor_name, category, currency, base_currency,
                    issue_date, due_date, new_charges_cents, previous_balance_cents,
                    payments_received_cents, adjustments_credits_cents, personal_excluded_cents,
                    tax_cents, total_amount_due_cents, extraction_tier, confidence_score,
                    validation_status, status, bpay_biller_code, bpay_crn, bpay_crn_type,
                    created_at, updated_at
                ) VALUES (
                    ?, 'default', ?, ?, ?, 'AUD', 'AUD',
                    '2026-04-01', '2026-04-15', ?, 0, 0, 0, 0, 0, ?,
                    'manual', 1.0, 'PASS', 'APPROVED', ?, ?, ?, ?, ?
                );
                """,
                (
                    bid,
                    "vp_origin" if cat == "electricity" else None,
                    "Origin Energy" if cat == "electricity" else cat.title(),
                    cat,
                    amt,
                    amt,
                    biller,
                    crn,
                    "fixed" if crn else None,
                    now_iso,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO bill_splits (
                    id, bill_id, target_type, resident_id, share_cents, paid_cents,
                    status, due_date, created_at, updated_at
                ) VALUES (?, ?, 'RESIDENT', ?, ?, 0, 'OPEN', '2026-04-15', ?, ?);
                """,
                (f"sp_{bid}", bid, alice_id, amt, now_iso, now_iso),
            )

        # Ingest Alice's $423.00 Osko inflow -> auto-settles all 3 splits & leaves -18c balance
        inflow_id = str(uuid.uuid4())
        bpay_id = str(uuid.uuid4())
        ingest_bank_events(
            conn,
            [
                {
                    "schema_version": "1.0.0",
                    "event_id": inflow_id,
                    "external_tx_id": "bs_alice_423",
                    "dedup_hash": compute_api_dedup_hash("banksync", acct_id, "bs_alice_423"),
                    "source_adapter": "banksync",
                    "trust_level": "authoritative_api",
                    "status": "SETTLED",
                    "account_id": acct_id,
                    "direction": "credit",
                    "amount_cents": 42300,
                    "currency": "AUD",
                    "occurred_at": "2026-04-02T01:00:00Z",
                    "settled_at": "2026-04-02T01:01:00Z",
                    "running_balance_cents": 42300,
                    "counterparty_name": "ALICE SMITH",
                    "description": "Fast Transfer From ALICE SMITH SH-2026-04-RENT SH-2026-04-ELEC SH-2026-04-NET",
                    "payment_rail": "npp_osko",
                    "bpay_biller_code": None,
                    "bpay_crn": None,
                    "osko_reference": "SH-2026-04-RENT SH-2026-04-ELEC SH-2026-04-NET",
                    "visibility_scope": "SHARED_HOUSE",
                    "payid_hint": "alice.smith@example.com",
                },
                {
                    "schema_version": "1.0.0",
                    "event_id": bpay_id,
                    "external_tx_id": "bs_origin_4782",
                    "dedup_hash": compute_api_dedup_hash("banksync", acct_id, "bs_origin_4782"),
                    "source_adapter": "banksync",
                    "trust_level": "authoritative_api",
                    "status": "SETTLED",
                    "account_id": acct_id,
                    "direction": "debit",
                    "amount_cents": 4782,
                    "currency": "AUD",
                    "occurred_at": "2026-04-06T01:00:00Z",
                    "settled_at": "2026-04-06T01:01:00Z",
                    "running_balance_cents": 37518,
                    "counterparty_name": "Origin Energy",
                    "description": "BPAY Origin Energy Biller 12345 CRN 100048291048",
                    "payment_rail": "bpay",
                    "bpay_biller_code": "12345",
                    "bpay_crn": "100048291048",
                    "osko_reference": None,
                    "visibility_scope": "SHARED_HOUSE",
                },
            ],
            registry=registry,
        )

        # Verify all 3 Alice splits PAID, bill_elec_apr PAID, and ledger balanced
        paid_splits = conn.execute(
            "SELECT COUNT(*) AS cnt FROM bill_splits WHERE resident_id = ? AND status = 'PAID';",
            (alice_id,),
        ).fetchone()
        assert paid_splits is not None and paid_splits["cnt"] == 3

        elec_bill = conn.execute("SELECT status FROM bills WHERE id = 'bill_elec_apr';").fetchone()
        assert elec_bill is not None and elec_bill["status"] == "PAID"

        je_check = conn.execute(
            """
            SELECT SUM(debit_cents) AS d, SUM(credit_cents) AS c
            FROM ledger_lines;
            """
        ).fetchone()
        assert je_check is not None and je_check["d"] == je_check["c"] == (42300 + 4782)

    # Cashflow forecast endpoint + exports
    cf = ingress.get(
        "/api/v1/banking/cashflow-forecast?horizon_days=30&what_if_delta_cents=-50000",
        headers=MEMBER_HEADERS,
    )
    assert cf.status_code == 200
    cf_data = cf.json()
    assert cf_data["horizon_days"] == 30
    assert cf_data["shortfall_cents"] > 0

    exp_csv = ingress.get("/api/v1/exports/ledger?format=csv", headers=MEMBER_HEADERS)
    assert exp_csv.status_code == 200
    assert "entry_number" in exp_csv.text

    exp_pdf = ingress.get("/api/v1/exports/ledger?format=pdf", headers=MEMBER_HEADERS)
    assert exp_pdf.status_code == 200
    assert exp_pdf.content.startswith(b"%PDF-")

    budget_ab = ingress.get(
        "/api/v1/exports/personal-budget?target=actual_budget", headers=MEMBER_HEADERS
    )
    assert budget_ab.status_code == 200
    assert "Date,Payee,Notes,Category,Amount" in budget_ab.text

    budget_ff = ingress.get(
        "/api/v1/exports/personal-budget?target=firefly_iii", headers=MEMBER_HEADERS
    )
    assert budget_ff.status_code == 200
    assert "date,description,category,amount,currency_code,type" in budget_ff.text

    rent_pkt = ingress.get("/api/v1/exports/rent-receipts-packet", headers=OWNER_HEADERS)
    assert rent_pkt.status_code == 200
    assert rent_pkt.content.startswith(b"%PDF-")


def test_redos_ast_hardening_and_rule_link_dedup(runtime_bundle: dict[str, Any]) -> None:
    ingress, owner_id, _ = _setup_house_with_residents(runtime_bundle)

    # All Challenger 3 ReDoS / backtracking constructs must return 400
    for evil_regex in (
        "(a|a)+",
        "(a|aa)+$",
        "([a-z]|a)+$",
        "((a)+)+",
        "(a+){2,}",
        "(?=foo)bar",
        r"(foo)\1",
    ):
        resp = ingress.post(
            "/api/v1/banking/rules",
            headers=OWNER_HEADERS,
            json={
                "name": "Evil",
                "match_regex": evil_regex,
                "action_type": "auto_promote_shared",
            },
        )
        assert resp.status_code == 400, f"Expected 400 for {evil_regex!r}, got {resp.status_code}"

    # Setup vendor + account + tag_vendor rule -> repeated /rules/apply must not duplicate links
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with runtime_bundle["registry"].db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO vendor_profiles (
                id, house_id, vendor_slug, vendor_name, category,
                created_at, updated_at
            ) VALUES (
                'vend_telstra_dedup', 'default', 'telstra-dedup', 'Telstra', 'internet', ?, ?
            );
            """,
            (now_iso, now_iso),
        )
    conn_resp = ingress.post(
        "/api/v1/banking/connections",
        headers=OWNER_HEADERS,
        json={
            "source_adapter": "csv_import",
            "institution_name": "CommBank",
            "label": "Rules Dedup",
        },
    )
    acct_id = conn_resp.json()["accounts"][0]["id"]

    ev_id = str(uuid.uuid4())
    with runtime_bundle["registry"].db.raw_connection() as conn, begin_immediate(conn):
        ingest_bank_events(
            conn,
            [
                {
                    "schema_version": "1.0.0",
                    "event_id": ev_id,
                    "external_tx_id": None,
                    "dedup_hash": compute_api_dedup_hash("csv_import", acct_id, "telstra-1"),
                    "source_adapter": "csv_import",
                    "trust_level": "authoritative_file",
                    "status": "SETTLED",
                    "account_id": acct_id,
                    "direction": "debit",
                    "amount_cents": 8900,
                    "currency": "AUD",
                    "occurred_at": "2026-04-08T00:00:00Z",
                    "settled_at": "2026-04-08T00:00:00Z",
                    "running_balance_cents": None,
                    "counterparty_name": "Telstra",
                    "description": "Direct Debit Telstra NBN",
                    "payment_rail": "becs_direct_debit",
                    "bpay_biller_code": None,
                    "bpay_crn": None,
                    "osko_reference": None,
                    "visibility_scope": "PRIVATE_QUARANTINE",
                }
            ],
            auto_reconcile=False,
        )

    r_create = ingress.post(
        "/api/v1/banking/rules",
        headers=OWNER_HEADERS,
        json={
            "name": "Tag Telstra",
            "match_regex": "telstra",
            "action_type": "tag_vendor",
            "target_vendor_id": "vend_telstra_dedup",
        },
    )
    assert r_create.status_code == 201

    assert ingress.post("/api/v1/banking/rules/apply", headers=OWNER_HEADERS).status_code == 200
    assert ingress.post("/api/v1/banking/rules/apply", headers=OWNER_HEADERS).status_code == 200

    with runtime_bundle["registry"].db.raw_connection() as conn:
        cnt_row = conn.execute(
            "SELECT COUNT(*) AS c FROM reconciliation_links WHERE bank_tx_event_id = ?;",
            (ev_id,),
        ).fetchone()
        assert cnt_row is not None and cnt_row["c"] == 1


def test_non_owner_admin_stripped_on_pending_reconciliations_and_osko_aliases(
    runtime_bundle: dict[str, Any],
) -> None:
    parsed = parse_npp_memo("SH-2026-04-SUB SH-2026-04-SUPP SH-2026-04-OTHER")
    assert parsed.categories == frozenset({"streaming", "consumables", "other"})

    ingress, owner_id, _ = _setup_house_with_residents(runtime_bundle)
    second_admin_headers = {
        "X-Remote-User-Id": "ha-unlinked-1",
        "X-Ingress-Path": "/api/hassio_ingress/abcdefgh12345678",
    }

    conn_resp = ingress.post(
        "/api/v1/banking/connections",
        headers=OWNER_HEADERS,
        json={
            "source_adapter": "csv_import",
            "institution_name": "CommBank",
            "label": "Mixed Pending Strip",
            "default_account_mode": "MIXED_PERSONAL",
        },
    )
    acct_id = conn_resp.json()["accounts"][0]["id"]
    ev_id = str(uuid.uuid4())
    with runtime_bundle["registry"].db.raw_connection() as conn, begin_immediate(conn):
        ingest_bank_events(
            conn,
            [
                {
                    "schema_version": "1.0.0",
                    "event_id": ev_id,
                    "external_tx_id": None,
                    "dedup_hash": compute_api_dedup_hash("csv_import", acct_id, "pend-mix-1"),
                    "source_adapter": "csv_import",
                    "trust_level": "authoritative_file",
                    "status": "SETTLED",
                    "account_id": acct_id,
                    "direction": "credit",
                    "amount_cents": 5000,
                    "currency": "AUD",
                    "occurred_at": "2026-04-09T00:00:00Z",
                    "settled_at": "2026-04-09T00:00:00Z",
                    "running_balance_cents": 999999,
                    "counterparty_name": "Unknown",
                    "description": "Shared unknown deposit",
                    "payment_rail": "npp_osko",
                    "bpay_biller_code": None,
                    "bpay_crn": None,
                    "osko_reference": None,
                    "visibility_scope": "PRIVATE_QUARANTINE",
                    "raw_text": "SECRET BALANCE RAW TEXT",
                    "source_metadata": {"sensitive": "yes"},
                }
            ],
            auto_reconcile=False,
        )
        conn.execute(
            """
            UPDATE bank_transactions
               SET visibility_scope = 'SHARED_HOUSE',
                   promoted_by_resident_id = ?,
                   promoted_at = '2026-04-09T01:00:00Z'
             WHERE event_id = ?;
            """,
            (owner_id, ev_id),
        )

    owner_pending = ingress.get("/api/v1/banking/reconciliation/pending", headers=OWNER_HEADERS)
    assert owner_pending.status_code == 200
    owner_match = next(x for x in owner_pending.json() if x["transaction"]["event_id"] == ev_id)
    assert owner_match["transaction"]["running_balance_cents"] == 999999
    assert owner_match["transaction"]["raw_text"] == "SECRET BALANCE RAW TEXT"

    other_pending = ingress.get(
        "/api/v1/banking/reconciliation/pending", headers=second_admin_headers
    )
    assert other_pending.status_code == 200
    other_match = next(x for x in other_pending.json() if x["transaction"]["event_id"] == ev_id)
    assert other_match["transaction"]["running_balance_cents"] is None
    assert other_match["transaction"]["raw_text"] is None
    assert other_match["transaction"]["source_metadata"] is None


async def test_ledger_delegation_partial_vendor_autopay_and_single_ha_event(
    runtime_bundle: dict[str, Any],
) -> None:
    from sharehouse.ledger.service import LedgerService

    registry = runtime_bundle["registry"]
    emitted_events: list[tuple[str, dict[str, Any]]] = []

    class _FakeBus:
        async def emit_ha_event(self, event_type: str, payload: dict[str, Any]) -> None:
            emitted_events.append((event_type, payload))

    registry.event_bus = _FakeBus()
    registry.ledger = LedgerService(registry)

    ingress, owner_id, alice_id = _setup_house_with_residents(runtime_bundle)
    conn_resp = ingress.post(
        "/api/v1/banking/connections",
        headers=OWNER_HEADERS,
        json={
            "source_adapter": "banksync",
            "institution_name": "Up",
            "label": "Ledger Delegation",
            "default_account_mode": "DEDICATED_HOUSE",
        },
    )
    acct_id = conn_resp.json()["accounts"][0]["id"]

    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO vendor_profiles (
                id, house_id, vendor_slug, vendor_name, category,
                created_at, updated_at
            ) VALUES (
                'vend_agl_ldg', 'default', 'agl-ldg', 'AGL', 'electricity', ?, ?
            );
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO bills (
                id, house_id, vendor_id, vendor_name, category, currency, base_currency,
                issue_date, due_date, new_charges_cents, previous_balance_cents,
                payments_received_cents, adjustments_credits_cents, personal_excluded_cents,
                tax_cents, total_amount_due_cents, extraction_tier, confidence_score,
                validation_status, status, payment_method, paid_by_resident_id,
                created_at, updated_at
            ) VALUES (
                'bill_partial_1', 'default', 'vend_agl_ldg', 'AGL', 'electricity', 'AUD', 'AUD',
                '2026-04-01', '2026-04-20', 10000, 0, 0, 0, 0, 0, 10000,
                'manual', 1.0, 'PASS', 'APPROVED', 'manual', NULL, ?, ?
            );
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO bills (
                id, house_id, vendor_id, vendor_name, category, currency, base_currency,
                issue_date, due_date, new_charges_cents, previous_balance_cents,
                payments_received_cents, adjustments_credits_cents, personal_excluded_cents,
                tax_cents, total_amount_due_cents, extraction_tier, confidence_score,
                validation_status, status, payment_method, paid_by_resident_id,
                created_at, updated_at
            ) VALUES (
                'bill_autopay_1', 'default', 'vend_agl_ldg', 'AGL', 'electricity', 'AUD', 'AUD',
                '2026-04-01', '2026-04-20', 5500, 0, 0, 0, 0, 0, 5500,
                'manual', 1.0, 'PASS', 'APPROVED', 'autopay', ?, ?, ?
            );
            """,
            (owner_id, now_iso, now_iso),
        )

        ev_inflow = str(uuid.uuid4())
        ev_partial_vendor = str(uuid.uuid4())
        ev_autopay = str(uuid.uuid4())
        ingest_bank_events(
            conn,
            [
                {
                    "schema_version": "1.0.0",
                    "event_id": ev_inflow,
                    "external_tx_id": "ldg-inflow-1",
                    "dedup_hash": compute_api_dedup_hash("banksync", acct_id, "ldg-inflow-1"),
                    "source_adapter": "banksync",
                    "trust_level": "authoritative_api",
                    "status": "SETTLED",
                    "account_id": acct_id,
                    "direction": "credit",
                    "amount_cents": 2000,
                    "currency": "AUD",
                    "occurred_at": "2026-04-10T01:00:00Z",
                    "settled_at": "2026-04-10T01:00:00Z",
                    "running_balance_cents": None,
                    "counterparty_name": "Alice Smith",
                    "description": "Transfer from Alice",
                    "payment_rail": "npp_osko",
                    "bpay_biller_code": None,
                    "bpay_crn": None,
                    "osko_reference": None,
                    "visibility_scope": "SHARED_HOUSE",
                },
                {
                    "schema_version": "1.0.0",
                    "event_id": ev_partial_vendor,
                    "external_tx_id": "ldg-vendor-part-1",
                    "dedup_hash": compute_api_dedup_hash("banksync", acct_id, "ldg-vendor-part-1"),
                    "source_adapter": "banksync",
                    "trust_level": "authoritative_api",
                    "status": "SETTLED",
                    "account_id": acct_id,
                    "direction": "debit",
                    "amount_cents": 6000,
                    "currency": "AUD",
                    "occurred_at": "2026-04-11T01:00:00Z",
                    "settled_at": "2026-04-11T01:00:00Z",
                    "running_balance_cents": None,
                    "counterparty_name": "AGL",
                    "description": "BPAY AGL partial",
                    "payment_rail": "bpay",
                    "bpay_biller_code": None,
                    "bpay_crn": None,
                    "osko_reference": None,
                    "visibility_scope": "SHARED_HOUSE",
                },
                {
                    "schema_version": "1.0.0",
                    "event_id": ev_autopay,
                    "external_tx_id": "ldg-autopay-1",
                    "dedup_hash": compute_api_dedup_hash("banksync", acct_id, "ldg-autopay-1"),
                    "source_adapter": "banksync",
                    "trust_level": "authoritative_api",
                    "status": "SETTLED",
                    "account_id": acct_id,
                    "direction": "debit",
                    "amount_cents": 5500,
                    "currency": "AUD",
                    "occurred_at": "2026-04-12T01:00:00Z",
                    "settled_at": "2026-04-12T01:00:00Z",
                    "running_balance_cents": None,
                    "counterparty_name": "AGL",
                    "description": "Direct Debit AGL",
                    "payment_rail": "becs_direct_debit",
                    "bpay_biller_code": None,
                    "bpay_crn": None,
                    "osko_reference": None,
                    "visibility_scope": "SHARED_HOUSE",
                },
            ],
            auto_reconcile=False,
        )

        # 1. Resident inflow emits sharehouse_payment_confirmed ONCE (not duplicated)
        emitted_events.clear()
        confirm_reconciliation(
            conn,
            transaction_event_id=ev_inflow,
            link_type="RESIDENT_INFLOW",
            resident_id=alice_id,
            confirmed_by_resident_id=owner_id,
            actor_user_id="ha_owner",
            registry=registry,
        )
        await asyncio.sleep(0)
        assert len([e for e in emitted_events if e[0] == "sharehouse_payment_confirmed"]) == 1

        # 2. Partial vendor settlement keeps PARTIALLY_PAID & supports settled_base_amount_cents FX delta
        je_part = confirm_reconciliation(
            conn,
            transaction_event_id=ev_partial_vendor,
            link_type="BILL_SETTLEMENT",
            bill_ids=["bill_partial_1"],
            settled_base_amount_cents=6025,
            fx_clearing_delta_cents=25,
            confirmed_by_resident_id=owner_id,
            actor_user_id="ha_owner",
            registry=registry,
        )
        bill_row = conn.execute("SELECT status FROM bills WHERE id = 'bill_partial_1';").fetchone()
        assert bill_row is not None and bill_row["status"] == "PARTIALLY_PAID"
        assert any(ln["account_code"] == "3900" for ln in je_part["lines"])

        # 3. AUTOPAY_REIMBURSEMENT credits 1100:<payer_resident_id> (NOT 1010)
        je_auto = confirm_reconciliation(
            conn,
            transaction_event_id=ev_autopay,
            link_type="AUTOPAY_REIMBURSEMENT",
            bill_ids=["bill_autopay_1"],
            confirmed_by_resident_id=owner_id,
            actor_user_id="ha_owner",
            registry=registry,
        )
        credit_accts = {
            (ln["account_code"], ln["resident_id"])
            for ln in je_auto["lines"]
            if ln["credit_cents"] > 0
        }
        assert ("1100", owner_id) in credit_accts
        assert all(ln["account_code"] != "1010" for ln in je_auto["lines"])
