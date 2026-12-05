"""API integration tests for bills, recurring schedules, ledger, payments, kitty, house & settlements."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from sharehouse.db.engine import begin_immediate

INGRESS_IP = "172.30.32.2"
INGRESS_PATH = "/api/hassio_ingress/abcdef0123456789"


def _ingress_headers(user_id: str) -> dict[str, str]:
    return {
        "X-Remote-User-Id": user_id,
        "X-Ingress-Path": INGRESS_PATH,
    }


def _bootstrap_and_seed(runtime_bundle: dict[str, Any]) -> TestClient:
    app = runtime_bundle["ingress_app"]
    client = TestClient(app, client=(INGRESS_IP, 50000))

    resp = client.post(
        "/api/v1/auth/bootstrap",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "house_name": "42 Maple ShareHouse",
            "default_currency": "AUD",
            "timezone": "Australia/Sydney",
            "vacancy_policy": "absorb_by_active",
        },
    )
    assert resp.status_code == 201

    # Seed Room 1, Room 2, Bob (member), Carol (former_tenant)
    r1 = client.post(
        "/api/v1/rooms",
        headers=_ingress_headers("ha-owner-1"),
        json={"name": "Master", "weight_milli": 1300, "base_rent_cents": 35000},
    )
    assert r1.status_code == 201
    r1_id = r1.json()["id"]

    r2 = client.post(
        "/api/v1/rooms",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "name": "Garden",
            "weight_milli": 1000,
            "base_rent_cents": 28000,
            "ha_submeter_entity_id": "sensor.garden_kwh",
        },
    )
    assert r2.status_code == 201
    r2_id = r2.json()["id"]

    db = runtime_bundle["registry"].db
    with db.raw_connection() as conn, begin_immediate(conn):
        admin_id = str(
            conn.execute("SELECT id FROM residents WHERE ha_user_id = 'ha-owner-1';").fetchone()[
                "id"
            ]
        )
        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, ha_user_id, display_name, full_name, role, is_active, created_at, updated_at
            ) VALUES
                ('res_bob', 'default', 'ha-member-1', 'Bob', 'Bob Member', 'member', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
                ('res_former', 'default', 'ha-former-1', 'Carol', 'Carol Former', 'former_tenant', 1, '2025-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
                ('res_guest', 'default', 'ha-guest-1', 'Dan', 'Dan Guest', 'guest', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
            """
        )
        conn.execute(
            """
            INSERT INTO occupancies (
                id, house_id, resident_id, room_id, move_in_date, move_out_date,
                bond_amount_cents, bond_custodian, prepaid_rent_cents, created_at, updated_at
            ) VALUES
                ('occ_admin', 'default', ?, ?, '2025-01-01', NULL, 140000, 'statutory_authority', 0, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
                ('occ_bob', 'default', 'res_bob', ?, '2026-01-01', NULL, 112000, 'head_tenant_sublease', 56000, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
                ('occ_former', 'default', 'res_former', ?, '2025-06-01', '2025-12-31', 100000, 'statutory_authority', 0, '2025-06-01T00:00:00Z', '2025-12-31T00:00:00Z');
            """,
            (admin_id, r1_id, r2_id, r2_id),
        )
    return client


def test_house_rooms_and_self_only_privacy_api(runtime_bundle: dict[str, Any]) -> None:
    client = _bootstrap_and_seed(runtime_bundle)

    # Admin updates house settings
    patch_h = client.patch(
        "/api/v1/house",
        headers=_ingress_headers("ha-owner-1"),
        json={"house_payid_type": "email", "house_payid_value": "house@example.com"},
    )
    assert patch_h.status_code == 200
    assert patch_h.json()["house_payid_value"] == "house@example.com"

    # Member cannot update house settings or rooms
    assert (
        client.patch(
            "/api/v1/house",
            headers=_ingress_headers("ha-member-1"),
            json={"house_name": "Hacked"},
        ).status_code
        == 403
    )

    # Self-only privacy: PATCH /privacy/me modifies caller only and forbids resident_id injection
    bad_priv = client.patch(
        "/api/v1/privacy/me",
        headers=_ingress_headers("ha-owner-1"),
        json={"resident_id": "res_bob", "presence_away_opt_in": True},
    )
    assert bad_priv.status_code == 422

    ok_priv = client.patch(
        "/api/v1/privacy/me",
        headers=_ingress_headers("ha-member-1"),
        json={
            "presence_away_opt_in": True,
            "ha_person_entity_id": "person.bob",
            "submeter_attribution_opt_in": True,
            "ha_submeter_entity_ids": ["sensor.bob_desk_kwh"],
        },
    )
    assert ok_priv.status_code == 200
    assert ok_priv.json()["resident_id"] == "res_bob"
    assert ok_priv.json()["submeter_attribution_opt_in"] is True

    sensors = client.get("/api/v1/privacy/sensors", headers=_ingress_headers("ha-member-1"))
    assert sensors.status_code == 200
    entity_ids = {b["entity_id"] for b in sensors.json()["bindings"]}
    assert {"sensor.garden_kwh", "person.bob", "sensor.bob_desk_kwh"} <= entity_ids


def test_bills_strict_int_idempotency_splitting_disputes_and_former_tenant_scope(
    runtime_bundle: dict[str, Any],
) -> None:
    client = _bootstrap_and_seed(runtime_bundle)

    # StrictInt rejects float 120.0
    bad_float = client.post(
        "/api/v1/bills",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "vendor_name": "Aussie Broadband",
            "category": "internet",
            "currency": "AUD",
            "issue_date": "2026-02-01",
            "new_charges_cents": 120.0,
        },
    )
    assert bad_float.status_code == 422

    # Idempotency-Key replays without duplicating bill
    b_hdrs = {**_ingress_headers("ha-owner-1"), "Idempotency-Key": "manual-bill-1"}
    payload = {
        "vendor_name": "Aussie Broadband",
        "category": "internet",
        "currency": "AUD",
        "issue_date": "2026-02-01",
        "due_date": "2026-02-15",
        "period_start": "2026-02-01",
        "period_end": "2026-02-28",
        "new_charges_cents": 9901,
    }
    r1 = client.post("/api/v1/bills", headers=b_hdrs, json=payload)
    r2 = client.post("/api/v1/bills", headers=b_hdrs, json=payload)
    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.json()["id"] == r2.json()["id"]
    bill_id = r1.json()["id"]

    # Split preview does not mutate resident_cent_debts
    prev = client.post(
        f"/api/v1/bills/{bill_id}/split-preview",
        headers=_ingress_headers("ha-member-1"),
        json={"split_strategy": "equal", "vacancy_policy": "absorb_by_active"},
    )
    assert prev.status_code == 200
    assert sum(s["share_cents"] for s in prev.json()["shares"]) == 9901

    db = runtime_bundle["registry"].db
    with db.raw_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM resident_cent_debts;").fetchone()[0] == 0

    # Approve bill -> seals ledger, blocks subsequent PATCH (409)
    app_resp = client.post(
        f"/api/v1/bills/{bill_id}/approve",
        headers=_ingress_headers("ha-owner-1"),
        json={"split_strategy": "equal", "vacancy_policy": "absorb_by_active"},
    )
    assert app_resp.status_code == 200
    assert app_resp.json()["status"] == "APPROVED"

    assert (
        client.patch(
            f"/api/v1/bills/{bill_id}",
            headers=_ingress_headers("ha-owner-1"),
            json={"new_charges_cents": 8000},
        ).status_code
        == 409
    )

    # former_tenant (moved out 2025-12-31) cannot read Feb 2026 bill (403) and does not see it in list
    assert (
        client.get(f"/api/v1/bills/{bill_id}", headers=_ingress_headers("ha-former-1")).status_code
        == 403
    )
    ft_list = client.get("/api/v1/bills", headers=_ingress_headers("ha-former-1"))
    assert ft_list.status_code == 200
    assert ft_list.json()["total"] == 0

    # Member disputes bill, admin resolves via amend_and_repost
    disp = client.post(
        f"/api/v1/bills/{bill_id}/dispute",
        headers=_ingress_headers("ha-member-1"),
        json={"reason": "Plan discount missing", "proposed_principal_cents": 8900},
    )
    assert disp.status_code == 200
    assert disp.json()["status"] == "DISPUTED"

    res_disp = client.post(
        f"/api/v1/bills/{bill_id}/dispute/resolve",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "resolution": "amend_and_repost",
            "memo": "Applied $10 promo credit",
            "replacement_new_charges_cents": 8900,
        },
    )
    assert res_disp.status_code == 200
    assert res_disp.json()["status"] == "APPROVED"
    assert res_disp.json()["splittable_principal_cents"] == 8900
    assert (
        client.get(f"/api/v1/bills/{bill_id}", headers=_ingress_headers("ha-owner-1")).json()[
            "status"
        ]
        == "VOIDED_AMENDED"
    )

    # Upload byte cap (> 5 MiB configured in tmp_options -> 413 Payload Too Large)
    oversized = b"%PDF-1.4\n" + b"0" * (5 * 1024 * 1024 + 1024)
    up_resp = client.post(
        "/api/v1/bills/upload",
        headers=_ingress_headers("ha-owner-1"),
        files={"file": ("huge.pdf", oversized, "application/pdf")},
    )
    assert up_resp.status_code == 413


def test_recurring_schedules_payments_kitty_and_move_out_settlement_pdf(
    runtime_bundle: dict[str, Any],
) -> None:
    client = _bootstrap_and_seed(runtime_bundle)

    # Recurring schedule + run-now (Jan 31 -> Feb 28)
    sched = client.post(
        "/api/v1/recurring-schedules",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "title": "Monthly Rent",
            "category": "rent",
            "cadence": "monthly",
            "rrule": "FREQ=MONTHLY;BYMONTHDAY=31",
            "next_run_date": "2026-01-31",
            "amount_cents": 200000,
            "currency": "AUD",
            "split_strategy": "room_weight",
            "vacancy_policy": "absorb_by_active",
            "auto_post": True,
        },
    )
    assert sched.status_code == 201
    sched_id = sched.json()["id"]
    run_res = client.post(
        f"/api/v1/recurring-schedules/{sched_id}/run-now",
        headers=_ingress_headers("ha-owner-1"),
    )
    assert run_res.status_code == 201
    assert run_res.json()["status"] == "APPROVED"

    # Member submits payment claim -> PENDING_CONFIRMATION -> Admin confirms -> CONFIRMED
    claim = client.post(
        "/api/v1/payments",
        headers=_ingress_headers("ha-member-1"),
        json={
            "payment_type": "resident_inflow",
            "amount_cents": 50000,
            "currency": "AUD",
            "osko_reference": "SH-2026-02-RENT",
            "effective_date": "2026-02-02",
        },
    )
    assert claim.status_code == 201
    assert claim.json()["status"] == "PENDING_CONFIRMATION"
    claim_id = claim.json()["payment_id"]

    conf = client.post(
        f"/api/v1/payments/{claim_id}/confirm",
        headers=_ingress_headers("ha-owner-1"),
    )
    assert conf.status_code == 200
    assert conf.json()["status"] == "CONFIRMED"
    assert conf.json()["journal_entry_id"] is not None

    # Kitty contribution + spend
    kc = client.post(
        "/api/v1/kitty/contributions",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "per_resident_cents": 2000,
            "resident_ids": ["res_bob"],
            "effective_date": "2026-02-03",
            "memo": "Feb kitty",
        },
    )
    assert kc.status_code == 201
    ks = client.post(
        "/api/v1/kitty/spend",
        headers=_ingress_headers("ha-member-1"),
        json={
            "amount_cents": 850,
            "description": "Dishwashing tablets",
            "funded_from": "kitty_cash",
        },
    )
    assert ks.status_code == 201
    kitty = client.get("/api/v1/kitty", headers=_ingress_headers("ha-member-1")).json()
    assert kitty["reserve_equity_cents"] == 1150

    # Move-out settlement guardrail: statutory_authority -> cash_bond_refund_cents == 0 strictly
    ft_prev = client.post(
        "/api/v1/settlements/res_former/preview",
        headers=_ingress_headers("ha-owner-1"),
        json={"move_out_date": "2025-12-31", "utility_mode": "final_clean_break"},
    )
    assert ft_prev.status_code == 200
    assert ft_prev.json()["bond_custodian"] == "statutory_authority"
    assert ft_prev.json()["cash_bond_refund_cents"] == 0

    # Head-tenant sublease resident Bob -> bond refund included, PDF generated & archived
    bob_fin = client.post(
        "/api/v1/settlements/res_bob/finalize",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "move_out_date": "2026-02-28",
            "utility_mode": "final_clean_break",
            "bond_deductions_cents": 12000,
        },
    )
    assert bob_fin.status_code == 201
    stl_data = bob_fin.json()
    assert stl_data["cash_bond_refund_cents"] == 100000
    assert stl_data["prepaid_rent_refund_cents"] == 56000
    stl_id = stl_data["id"]

    # Bob (now former_tenant) can download his own settlement PDF; guest cannot
    pdf_resp = client.get(
        f"/api/v1/settlements/{stl_id}/pdf",
        headers=_ingress_headers("ha-member-1"),
    )
    assert pdf_resp.status_code == 200
    assert pdf_resp.headers["content-type"].startswith("application/pdf")
    assert pdf_resp.content.startswith(b"%PDF-")

    assert (
        client.get(
            f"/api/v1/settlements/{stl_id}/pdf",
            headers=_ingress_headers("ha-guest-1"),
        ).status_code
        == 403
    )

    # Ledger balances & simplify-debts respond cleanly
    assert (
        client.get("/api/v1/ledger/balances", headers=_ingress_headers("ha-owner-1")).status_code
        == 200
    )
    assert (
        client.get(
            "/api/v1/ledger/simplify-debts", headers=_ingress_headers("ha-owner-1")
        ).status_code
        == 200
    )


def _make_sample_pdf_bytes(text: str) -> bytes:
    import io

    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    for idx, line in enumerate(text.splitlines()):
        c.drawString(72, 760 - idx * 16, line)
    c.showPage()
    c.save()
    return buf.getvalue()


def test_regression_api_bounds_upload_amendments_rooms_and_settlements(
    runtime_bundle: dict[str, Any],
) -> None:
    """Regression coverage for bps bounds, StrictInt, upload mapping, PAID supersede, itemized amend, room 409, recurring 422, settlement disk guard."""
    import pytest
    from pydantic import ValidationError

    from sharehouse.schemas.bills import ExtractedBill, FxMetadata

    # StrictInt rejects floats/bools on FxMetadata and ExtractedBill.tax_rate_bps
    with pytest.raises(ValidationError):
        FxMetadata(fx_numerator=1.0, fx_denominator=1)
    with pytest.raises(ValidationError):
        FxMetadata(fx_numerator=1, fx_denominator=2.0)
    with pytest.raises(ValidationError):
        ExtractedBill.model_validate(
            {
                "schema_version": "1.0.0",
                "vendor_name": "Origin Energy",
                "category": "electricity",
                "currency": "AUD",
                "issue_date": "2026-02-01",
                "due_date": None,
                "period_start": None,
                "period_end": None,
                "new_charges_cents": 1000,
                "previous_balance_cents": 0,
                "payments_received_cents": 0,
                "adjustments_credits_cents": 0,
                "tax_cents": 0,
                "total_amount_due_cents": 1000,
                "meter_read_type": "actual",
                "payment_method": "manual",
                "extraction_tier": "manual",
                "confidence_score": 1.0,
                "validation_status": "PASS",
                "payment_refs": {},
                "tax_rate_bps": 1000.0,
            }
        )

    client = _bootstrap_and_seed(runtime_bundle)
    db = runtime_bundle["registry"].db

    # 1. Duplicate room name on PATCH /api/v1/rooms/{id} returns 409 (not 500)
    rooms = client.get("/api/v1/rooms", headers=_ingress_headers("ha-owner-1")).json()
    garden = next(r for r in rooms if r["name"] == "Garden")
    dup_room = client.patch(
        f"/api/v1/rooms/{garden['id']}",
        headers=_ingress_headers("ha-owner-1"),
        json={"name": "Master"},
    )
    assert dup_room.status_code == 409

    # 2. bps_by_resident out of 0..10000 rejected with 422 even when sum == 10000
    bad_bps_create = client.post(
        "/api/v1/bills",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "vendor_name": "Origin Energy",
            "category": "electricity",
            "currency": "AUD",
            "issue_date": "2026-02-01",
            "new_charges_cents": 10000,
            "split_strategy": "percentage_bps",
            "bps_by_resident": {"res_bob": 15000, "res_other": -5000},
        },
    )
    assert bad_bps_create.status_code == 422

    # 3. Itemized bill dispute -> amend_and_repost copies bill_line_items onto new_bill_id
    item_bill_resp = client.post(
        "/api/v1/bills",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "vendor_name": "Coles",
            "category": "consumables",
            "currency": "AUD",
            "issue_date": "2026-02-05",
            "new_charges_cents": 10000,
            "split_strategy": "itemized_lines",
            "line_items": [
                {
                    "description": "Shared soap",
                    "charge_type": "other",
                    "amount_cents": 4000,
                    "allocation_mode": "house_split",
                },
                {
                    "description": "Bob coffee",
                    "charge_type": "other",
                    "amount_cents": 4000,
                    "allocation_mode": "subset_split",
                    "assigned_resident_ids": ["res_bob"],
                },
                {
                    "description": "Personal shampoo",
                    "charge_type": "other",
                    "amount_cents": 2000,
                    "allocation_mode": "personal_excluded",
                },
            ],
        },
    )
    assert item_bill_resp.status_code == 201
    item_bill_id = item_bill_resp.json()["id"]

    # Also verify split-preview rejects negative bps
    assert (
        client.post(
            f"/api/v1/bills/{item_bill_id}/split-preview",
            headers=_ingress_headers("ha-owner-1"),
            json={
                "split_strategy": "percentage_bps",
                "vacancy_policy": "absorb_by_active",
                "bps_by_resident": {"res_bob": 15000, "res_x": -5000},
            },
        ).status_code
        == 422
    )

    app_item = client.post(
        f"/api/v1/bills/{item_bill_id}/approve",
        headers=_ingress_headers("ha-owner-1"),
        json={"split_strategy": "itemized_lines", "vacancy_policy": "absorb_by_active"},
    )
    assert app_item.status_code == 200
    assert app_item.json()["splittable_principal_cents"] == 8000

    assert (
        client.post(
            f"/api/v1/bills/{item_bill_id}/dispute",
            headers=_ingress_headers("ha-member-1"),
            json={"reason": "Check line items"},
        ).status_code
        == 200
    )
    res_item = client.post(
        f"/api/v1/bills/{item_bill_id}/dispute/resolve",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "resolution": "amend_and_repost",
            "memo": "Re-posted with updated charges",
            "replacement_new_charges_cents": 10000,
        },
    )
    assert res_item.status_code == 200
    new_item_bill_id = res_item.json()["id"]
    with db.raw_connection() as conn:
        copied_items = conn.execute(
            "SELECT allocation_mode, amount_cents FROM bill_line_items WHERE bill_id = ? ORDER BY line_order ASC;",
            (new_item_bill_id,),
        ).fetchall()
        assert [(str(r["allocation_mode"]), int(r["amount_cents"])) for r in copied_items] == [
            ("house_split", 4000),
            ("subset_split", 4000),
            ("personal_excluded", 2000),
        ]

    # 4. Superseding a PAID bill returns 409 cleanly (no 500 trigger crash)
    paid_bill = client.post(
        "/api/v1/bills",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "vendor_name": "Origin Energy",
            "category": "electricity",
            "currency": "AUD",
            "issue_date": "2026-02-01",
            "new_charges_cents": 5000,
        },
    ).json()["id"]
    assert (
        client.post(
            f"/api/v1/bills/{paid_bill}/approve",
            headers=_ingress_headers("ha-owner-1"),
            json={"split_strategy": "equal", "vacancy_policy": "absorb_by_active"},
        ).status_code
        == 200
    )
    with db.raw_connection() as conn, begin_immediate(conn):
        conn.execute("UPDATE bills SET status = 'PAID' WHERE id = ?;", (paid_bill,))
        sup_bill = "bill_supersedes_paid"
        conn.execute(
            """
            INSERT INTO bills (
                id, house_id, supersedes_bill_id, vendor_name, category, currency, base_currency,
                fx_numerator, fx_denominator, fx_fee_cents, issue_date, new_charges_cents,
                previous_balance_cents, payments_received_cents, adjustments_credits_cents,
                personal_excluded_cents, tax_cents, total_amount_due_cents,
                meter_read_type, payment_method, extraction_tier, confidence_score,
                validation_status, status, split_strategy, vacancy_policy_applied,
                created_at, updated_at
            ) VALUES (?, 'default', ?, 'Origin Energy', 'electricity', 'AUD', 'AUD', 1, 1, 0, '2026-02-10', 4500, 0, 0, 0, 0, 0, 4500, 'actual', 'manual', 'manual', 1.0, 'PASS', 'NEEDS_REVIEW', 'equal', 'absorb_by_active', '2026-02-10T00:00:00Z', '2026-02-10T00:00:00Z');
            """,
            (sup_bill, paid_bill),
        )
    sup_resp = client.post(
        f"/api/v1/bills/{sup_bill}/approve",
        headers=_ingress_headers("ha-owner-1"),
        json={"split_strategy": "equal", "vacancy_policy": "absorb_by_active"},
    )
    assert sup_resp.status_code == 409

    # 5. POST /api/v1/bills/upload error mapping (415, 422), category+notes forwarding, and 200 on duplicate
    bad_magic = client.post(
        "/api/v1/bills/upload",
        headers=_ingress_headers("ha-owner-1"),
        files={"file": ("not_a_pdf.txt", b"hello world", "text/plain")},
    )
    assert bad_magic.status_code == 415

    corrupt_pdf = client.post(
        "/api/v1/bills/upload",
        headers=_ingress_headers("ha-owner-1"),
        files={"file": ("corrupt.pdf", b"%PDF-1.4\ngarbage_not_valid_xref", "application/pdf")},
    )
    assert corrupt_pdf.status_code == 422

    sample_pdf = _make_sample_pdf_bytes(
        "Origin Energy\nTax Invoice 998877\nIssue Date: 01 Feb 2026\nTotal Amount Due: $110.00\n"
    )
    up_ok = client.post(
        "/api/v1/bills/upload",
        headers=_ingress_headers("ha-owner-1"),
        files={"file": ("origin_sample.pdf", sample_pdf, "application/pdf")},
        data={"category": "gas", "notes": "Uploaded via test"},
    )
    assert up_ok.status_code == 201
    assert up_ok.json()["extracted"]["category"] == "gas"
    assert up_ok.json()["extracted"]["notes"] == "Uploaded via test"

    up_dup = client.post(
        "/api/v1/bills/upload",
        headers=_ingress_headers("ha-owner-1"),
        files={"file": ("origin_sample.pdf", sample_pdf, "application/pdf")},
    )
    assert up_dup.status_code == 200
    assert up_dup.json()["id"] == up_ok.json()["id"]

    # 6. Recurring schedule run-now catches SplitValidationError/LedgerError -> 422
    bad_sched = client.post(
        "/api/v1/recurring-schedules",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "title": "Bad BPS Schedule",
            "category": "internet",
            "cadence": "monthly",
            "rrule": "FREQ=MONTHLY;BYMONTHDAY=1",
            "next_run_date": "2026-03-01",
            "amount_cents": 10000,
            "currency": "AUD",
            "split_strategy": "percentage_bps",
            "split_rule": {"bps_by_resident": {"res_bob": 5000}},
            "auto_post": True,
        },
    )
    assert bad_sched.status_code == 201
    run_bad = client.post(
        f"/api/v1/recurring-schedules/{bad_sched.json()['id']}/run-now",
        headers=_ingress_headers("ha-owner-1"),
    )
    assert run_bad.status_code == 422

    # 7. Settlement conflict (409) does not leave orphan PDF on disk
    stl_1 = client.post(
        "/api/v1/settlements/res_bob/finalize",
        headers=_ingress_headers("ha-owner-1"),
        json={"move_out_date": "2026-02-28", "utility_mode": "final_clean_break"},
    )
    assert stl_1.status_code == 201
    stl_dir = runtime_bundle["options"].resolved_attachments_dir / "settlements"
    before_pdfs = sorted(p.name for p in stl_dir.glob("*.pdf"))
    stl_2 = client.post(
        "/api/v1/settlements/res_bob/finalize",
        headers=_ingress_headers("ha-owner-1"),
        json={"move_out_date": "2026-02-28", "utility_mode": "final_clean_break"},
    )
    assert stl_2.status_code == 409
    after_pdfs = sorted(p.name for p in stl_dir.glob("*.pdf"))
    assert after_pdfs == before_pdfs
