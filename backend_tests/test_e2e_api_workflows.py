"""Cross-domain whole-stack E2E API workflows across :8099, :8098, :8097 & frontend/dist."""

from __future__ import annotations

import io
import re
import sqlite3
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from sharehouse.api.app import (
    build_shared_runtime,
    create_ingress_app,
    create_portal_app,
)
from sharehouse.config import RuntimeOptions
from sharehouse.security.auth_ingress import HaCoreAuthCache

INGRESS_CLIENT = ("172.30.32.2", 50000)
PORTAL_CLIENT = ("198.51.100.42", 51000)
CORE_CLIENT = ("172.30.32.1", 52000)
VALID_INGRESS_PATH = "/api/hassio_ingress/sharehouseToken_123456"
FRONTEND_DIST_DIR = Path(__file__).resolve().parents[1] / "frontend" / "dist"


def _make_origin_energy_pdf_bytes() -> bytes:
    """Render a deterministic Origin Energy tax invoice PDF via ReportLab."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    lines = [
        "Origin Energy Electricity Pty Ltd",
        "Tax Invoice",
        "Account Number: AC-998877",
        "Invoice Number: INV-900123",
        "National Metering Identifier (NMI): 6305012345",
        "Issue Date: 01 Jul 2026",
        "Due Date: 21 Jul 2026",
        "Billing Period: 01 Jun 2026 to 30 Jun 2026",
        "Reading Type: Actual",
        "Total Usage: 800 kWh",
        "Previous Balance: $0.00",
        "Payments Received: $0.00",
        "New Charges: $330.00",
        "Total GST: $30.00",
        "Total Amount Due: $330.00",
        "Biller Code: 12345",
        "CRN: 987654321",
    ]
    y = 780
    c.setFont("Helvetica", 11)
    for line in lines:
        c.drawString(50, y, line)
        y -= 20
    c.showPage()
    c.save()
    return buf.getvalue()


def _assert_ledger_conserved(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(ll.debit_cents), 0) AS total_debit,
               COALESCE(SUM(ll.credit_cents), 0) AS total_credit
        FROM ledger_lines ll
        JOIN journal_entries je ON je.id = ll.journal_entry_id
        WHERE je.is_posted = 1;
        """
    ).fetchone()
    assert row is not None
    assert int(row["total_debit"]) == int(row["total_credit"])
    assert int(row["total_debit"]) > 0

    unposted = conn.execute(
        "SELECT COUNT(*) AS cnt FROM journal_entries WHERE is_posted = 0;"
    ).fetchone()
    assert unposted is not None
    assert int(unposted["cnt"]) == 0


@pytest.mark.asyncio
async def test_e2e_financial_bill_upload_quarantine_reconcile_settlement_and_audit(
    runtime_bundle,
) -> None:
    ingress_app = runtime_bundle["ingress_app"]
    portal_app = runtime_bundle["portal_app"]
    db = runtime_bundle["registry"].db

    async with (
        AsyncClient(
            transport=ASGITransport(app=ingress_app, client=INGRESS_CLIENT),
            base_url="http://ingress.local",
        ) as ing,
        AsyncClient(
            transport=ASGITransport(app=portal_app, client=PORTAL_CLIENT),
            base_url="https://portal.example",
        ) as portal,
    ):
        alice_hdr = {"X-Remote-User-Id": "ha-owner-1", "X-Ingress-Path": VALID_INGRESS_PATH}
        bob_hdr = {"X-Remote-User-Id": "ha-member-1", "X-Ingress-Path": VALID_INGRESS_PATH}

        # 1. First-boot bootstrap -> house -> rooms -> residents
        r_boot = await ing.post(
            "/api/v1/auth/bootstrap",
            headers=alice_hdr,
            json={
                "house_name": "E2E ShareHouse",
                "default_currency": "AUD",
                "timezone": "Australia/Sydney",
                "vacancy_policy": "absorb_by_active",
            },
        )
        assert r_boot.status_code == 201
        alice_id = r_boot.json()["resident_id"]

        r_house = await ing.patch(
            "/api/v1/house",
            headers=alice_hdr,
            json={
                "house_payid_type": "email",
                "house_payid_value": "house@example.com",
                "wifi_ssid": "ShareHouseWiFi",
            },
        )
        assert r_house.status_code == 200
        assert r_house.json()["house_payid_value"] == "house@example.com"

        r_room1 = await ing.post(
            "/api/v1/rooms",
            headers=alice_hdr,
            json={"name": "Master Bedroom", "weight_milli": 1000},
        )
        assert r_room1.status_code == 201
        room1_id = r_room1.json()["id"]

        r_room2 = await ing.post(
            "/api/v1/rooms",
            headers=alice_hdr,
            json={"name": "Sunny Room", "weight_milli": 1000},
        )
        assert r_room2.status_code == 201
        room2_id = r_room2.json()["id"]

        # Give Alice an occupancy in Room 1 so both Alice and Bob occupy during the bill period
        with db.raw_connection() as conn:
            conn.execute(
                """
                INSERT INTO occupancies (
                    id, house_id, resident_id, room_id, move_in_date,
                    bond_amount_cents, bond_custodian, prepaid_rent_cents,
                    created_at, updated_at
                ) VALUES (
                    'occ_alice_1', 'default', ?, ?, '2026-01-01',
                    0, 'statutory_authority', 0,
                    '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
                );
                """,
                (alice_id, room1_id),
            )
            conn.commit()

        r_bob = await ing.post(
            "/api/v1/residents",
            headers=alice_hdr,
            json={
                "ha_user_id": "ha-member-1",
                "display_name": "Bob",
                "full_name": "Bob Member",
                "email": "bob@example.com",
                "role": "member",
                "room_id": room2_id,
                "move_in_date": "2026-01-01",
                "bond_amount_cents": 120000,
                "bond_custodian": "head_tenant_sublease",
            },
        )
        assert r_bob.status_code == 201
        bob_id = r_bob.json()["id"]

        # Also test invite creation (:8099) + invite claim (:8098) for external portal password login
        r_inv = await ing.post(
            "/api/v1/auth/invites",
            headers=alice_hdr,
            json={
                "resident_id": bob_id,
                "role": "member",
                "invite_type": "onboarding_invite",
                "ttl_hours": 24,
            },
        )
        assert r_inv.status_code == 201
        invite_token = r_inv.json()["token"]

        r_claim = await portal.post(
            "/api/v1/auth/invites/claim",
            json={"token": invite_token, "password": "BobSecurePassword123!"},
        )
        assert r_claim.status_code == 200
        assert r_claim.json()["resident_id"] == bob_id

        # 2. Bill upload -> Stage 2/3A extraction -> Split preview -> HITL approval
        pdf_bytes = _make_origin_energy_pdf_bytes()
        r_up = await ing.post(
            "/api/v1/bills/upload",
            headers=alice_hdr,
            files={"file": ("origin_elec_jul2026.pdf", pdf_bytes, "application/pdf")},
        )
        assert r_up.status_code == 201
        bill = r_up.json()
        bill_id = bill["id"]
        assert bill["status"] == "NEEDS_REVIEW"
        assert bill["extracted"]["vendor_name"] == "Origin Energy"
        assert bill["extracted"]["new_charges_cents"] == 33000
        assert bill["extracted"]["tax_cents"] == 3000

        r_prev = await ing.post(
            f"/api/v1/bills/{bill_id}/split-preview",
            headers=bob_hdr,
            json={"split_strategy": "equal", "vacancy_policy": "absorb_by_active"},
        )
        assert r_prev.status_code == 200
        preview_shares = r_prev.json()["shares"]
        assert sum(s["share_cents"] for s in preview_shares) == 33000
        assert len(preview_shares) == 2

        r_app = await ing.post(
            f"/api/v1/bills/{bill_id}/approve",
            headers=alice_hdr,
            json={"split_strategy": "equal", "vacancy_policy": "absorb_by_active"},
        )
        assert r_app.status_code == 200
        assert r_app.json()["status"] == "APPROVED"

        with db.raw_connection() as conn:
            _assert_ledger_conserved(conn)

        r_bals = await ing.get("/api/v1/ledger/balances", headers=bob_hdr)
        assert r_bals.status_code == 200
        bal_map = {
            r["resident_id"]: r["operational_receivable_cents"] for r in r_bals.json()["residents"]
        }
        assert bal_map[alice_id] == 16500
        assert bal_map[bob_id] == 16500

        # 3. CSV Banking ingest -> PRIVATE_QUARANTINE isolation -> promote -> reconcile
        r_conn = await ing.post(
            "/api/v1/banking/connections",
            headers=alice_hdr,
            json={
                "source_adapter": "csv_import",
                "institution_name": "Commonwealth Bank",
                "label": "Alice Everyday Mixed",
                "default_account_mode": "MIXED_PERSONAL",
            },
        )
        assert r_conn.status_code == 201
        acct_id = r_conn.json()["accounts"][0]["id"]

        # CommBank headerless reverse-chronological CSV (Date, Amount, Description, Balance)
        cba_csv = (
            b'10/07/2026,"+165.00","OSKO BOB SH-2026-07-ELEC","+$1,165.00"\n'
            b'09/07/2026,"-6.50","PRIVATE COFFEE SHOP MELB","+$1,000.00"\n'
        )
        r_imp = await ing.post(
            "/api/v1/banking/imports",
            headers=alice_hdr,
            data={"account_id": acct_id, "bank_preset": "cba_netbank_csv", "dry_run": "false"},
            files={"file": ("cba.csv", cba_csv, "text/csv")},
        )
        assert r_imp.status_code == 201
        assert r_imp.json()["imported_count"] == 2
        assert r_imp.json()["quarantined_count"] == 2

        # Member CANNOT view quarantine (403) and sees 0 shared transactions
        assert (await ing.get("/api/v1/banking/quarantine", headers=bob_hdr)).status_code == 403
        r_tx_bob_before = await ing.get("/api/v1/banking/transactions", headers=bob_hdr)
        assert r_tx_bob_before.status_code == 200
        assert r_tx_bob_before.json()["total"] == 0

        # Admin sees both quarantined items and promotes ONLY Bob's inflow
        r_q = await ing.get("/api/v1/banking/quarantine", headers=alice_hdr)
        assert r_q.status_code == 200
        q_items = r_q.json()["items"]
        assert len(q_items) == 2
        inflow_tx = next(t for t in q_items if t["amount_cents"] == 16500)
        coffee_tx = next(t for t in q_items if t["amount_cents"] == 650)

        r_prom = await ing.post(
            f"/api/v1/banking/quarantine/{inflow_tx['event_id']}/promote",
            headers=alice_hdr,
            json={"reconcile_bill_ids": [bill_id], "resident_id": bob_id, "memo": "Bob elec share"},
        )
        assert r_prom.status_code == 200
        assert r_prom.json()["visibility_scope"] == "SHARED_HOUSE"

        # Member sees ONLY the promoted row, with mixed-account private fields stripped
        r_tx_bob_after = await ing.get("/api/v1/banking/transactions", headers=bob_hdr)
        assert r_tx_bob_after.status_code == 200
        assert r_tx_bob_after.json()["total"] == 1
        visible_tx = r_tx_bob_after.json()["items"][0]
        assert visible_tx["event_id"] == inflow_tx["event_id"]
        assert visible_tx["running_balance_cents"] is None
        assert visible_tx["raw_text"] is None
        assert coffee_tx["event_id"] != visible_tx["event_id"]

        # Reconcile Bob's inflow against the bill
        r_rec = await ing.post(
            "/api/v1/banking/reconciliation/match",
            headers=alice_hdr,
            json={
                "transaction_event_id": inflow_tx["event_id"],
                "link_type": "RESIDENT_INFLOW",
                "bill_ids": [bill_id],
                "resident_id": bob_id,
            },
        )
        assert r_rec.status_code == 200

        with db.raw_connection() as conn:
            _assert_ledger_conserved(conn)

        r_bals2 = await ing.get("/api/v1/ledger/balances", headers=alice_hdr)
        bal_map2 = {
            r["resident_id"]: r["operational_receivable_cents"] for r in r_bals2.json()["residents"]
        }
        assert bal_map2[bob_id] == 0
        assert bal_map2[alice_id] == 16500

        # 4. Debt simplification
        r_simp = await ing.get("/api/v1/ledger/simplify-debts", headers=alice_hdr)
        assert r_simp.status_code == 200
        assert r_simp.json()["transfers"][0]["from_resident_id"] == alice_id
        assert r_simp.json()["transfers"][0]["amount_cents"] == 16500

        # 5. Move-out settlement & ReportLab PDF
        r_set_prev = await ing.post(
            f"/api/v1/settlements/{bob_id}/preview",
            headers=alice_hdr,
            json={"move_out_date": "2026-07-15", "utility_mode": "final_clean_break"},
        )
        assert r_set_prev.status_code == 200
        assert r_set_prev.json()["cash_bond_refund_cents"] == 120000

        r_set_fin = await ing.post(
            f"/api/v1/settlements/{bob_id}/finalize",
            headers=alice_hdr,
            json={"move_out_date": "2026-07-15", "utility_mode": "final_clean_break"},
        )
        assert r_set_fin.status_code == 201
        stl_id = r_set_fin.json()["id"]
        assert r_set_fin.json()["status"] == "SETTLED"

        r_stl_pdf = await ing.get(f"/api/v1/settlements/{stl_id}/pdf", headers=bob_hdr)
        assert r_stl_pdf.status_code == 200
        assert r_stl_pdf.headers["content-type"] == "application/pdf"
        assert r_stl_pdf.content.startswith(b"%PDF-")

        with db.raw_connection() as conn:
            _assert_ledger_conserved(conn)

        # 6. Audit chain cryptographic verification
        r_audit = await ing.get("/api/v1/audit/verify", headers=alice_hdr)
        assert r_audit.status_code == 200
        audit_data = r_audit.json()
        assert audit_data["valid"] is True
        assert audit_data["checked_rows"] >= 6
        assert audit_data["first_broken_id"] is None


@pytest.mark.asyncio
async def test_e2e_household_ops_kiosk_ics_and_core_8097(runtime_bundle) -> None:
    ingress_app = runtime_bundle["ingress_app"]
    portal_app = runtime_bundle["portal_app"]
    core_app = runtime_bundle["core_app"]
    db = runtime_bundle["registry"].db
    vault = runtime_bundle["registry"].vault

    kiosk_token = "kiosk-e2e-bearer-token-9876543210"
    core_token = "core-e2e-bearer-token-1234567890"
    vault.create_secret(
        category="portal_signing",
        label="Kitchen Kiosk Token",
        plaintext_value=kiosk_token,
        secret_id="kiosk_wall_tablet",
    )
    vault.create_secret(
        category="core_integration",
        label="HACS Companion Token",
        plaintext_value=core_token,
        secret_id="core_hacs_e2e",
    )

    alice_hdr = {"X-Remote-User-Id": "ha-owner-1", "X-Ingress-Path": VALID_INGRESS_PATH}
    bob_hdr = {"X-Remote-User-Id": "ha-member-1", "X-Ingress-Path": VALID_INGRESS_PATH}
    kiosk_hdr = {"Authorization": f"Bearer {kiosk_token}"}
    core_hdr = {"Authorization": f"Bearer {core_token}"}

    async with (
        AsyncClient(
            transport=ASGITransport(app=ingress_app, client=INGRESS_CLIENT),
            base_url="http://ingress.local",
        ) as ing,
        AsyncClient(
            transport=ASGITransport(app=portal_app, client=PORTAL_CLIENT),
            base_url="https://portal.example",
        ) as portal,
        AsyncClient(
            transport=ASGITransport(app=core_app, client=CORE_CLIENT),
            base_url="http://core.local",
        ) as core,
    ):
        # Bootstrap & setup residents + 1 approved electricity bill for energy-backfill
        r_boot = await ing.post(
            "/api/v1/auth/bootstrap",
            headers=alice_hdr,
            json={
                "house_name": "Ops House",
                "default_currency": "AUD",
                "timezone": "Australia/Sydney",
                "vacancy_policy": "absorb_by_active",
            },
        )
        assert r_boot.status_code == 201
        alice_id = r_boot.json()["resident_id"]

        r_room = await ing.post(
            "/api/v1/rooms", headers=alice_hdr, json={"name": "Room A", "weight_milli": 1000}
        )
        room_id = r_room.json()["id"]
        with db.raw_connection() as conn:
            conn.execute(
                """
                INSERT INTO occupancies (
                    id, house_id, resident_id, room_id, move_in_date,
                    bond_amount_cents, bond_custodian, prepaid_rent_cents,
                    created_at, updated_at
                ) VALUES (
                    'occ_a_ops', 'default', ?, ?, '2026-01-01',
                    0, 'statutory_authority', 0,
                    '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
                );
                """,
                (alice_id, room_id),
            )
            conn.commit()

        r_bob = await ing.post(
            "/api/v1/residents",
            headers=alice_hdr,
            json={
                "ha_user_id": "ha-member-1",
                "display_name": "Bob",
                "full_name": "Bob Member",
                "role": "member",
                "room_id": room_id,
                "move_in_date": "2026-01-01",
            },
        )
        assert r_bob.status_code == 201
        bob_id = r_bob.json()["id"]

        r_bill = await ing.post(
            "/api/v1/bills",
            headers=alice_hdr,
            json={
                "vendor_name": "Origin Energy",
                "category": "electricity",
                "currency": "AUD",
                "issue_date": "2026-07-01",
                "due_date": "2026-07-20",
                "period_start": "2026-06-01",
                "period_end": "2026-06-30",
                "new_charges_cents": 20000,
                "tax_cents": 1818,
                "auto_post": True,
            },
        )
        assert r_bill.status_code == 201

        # 1. Chores rotation & completion
        r_chore = await ing.post(
            "/api/v1/chores",
            headers=alice_hdr,
            json={
                "name": "Take Out Bins",
                "effort_points": 2,
                "assignment_mode": "round_robin",
                "recurrence_rrule": "FREQ=WEEKLY;BYDAY=SU",
            },
        )
        assert r_chore.status_code == 201
        r_occs = await ing.get("/api/v1/chores/occurrences", headers=alice_hdr)
        assert r_occs.status_code == 200
        occ_id = r_occs.json()[0]["id"]

        r_comp = await ing.post(
            f"/api/v1/chores/occurrences/{occ_id}/complete",
            headers=alice_hdr,
            json={"channel": "ingress_ui"},
        )
        assert r_comp.status_code == 200
        assert r_comp.json()["status"] == "COMPLETED"

        # 2. Consumables Bought It on :8099 (posts to ledger) vs :8098 Kiosk (202 pending_action_queue)
        r_cons1 = await ing.post(
            "/api/v1/consumables",
            headers=alice_hdr,
            json={"name": "Dish Soap", "funding_source": "equal_split", "sync_ha_todo": False},
        )
        assert r_cons1.status_code == 201
        cons1_id = r_cons1.json()["id"]

        r_bought_ing = await ing.post(
            f"/api/v1/consumables/{cons1_id}/bought",
            headers=alice_hdr,
            json={"amount_cents": 1200, "funding_source": "equal_split"},
        )
        assert r_bought_ing.status_code in (200, 201)
        with db.raw_connection() as conn:
            _assert_ledger_conserved(conn)

        # Kiosk summary & Kiosk 202 queue guardrail on :8098
        r_kiosk_sum = await portal.get("/api/v1/kiosk/summary", headers=kiosk_hdr)
        assert r_kiosk_sum.status_code == 200
        assert r_kiosk_sum.json()["privacy_lock_active"] is True
        assert "residents" not in r_kiosk_sum.json()

        r_cons2 = await portal.post(
            "/api/v1/consumables",
            headers=kiosk_hdr,
            json={"name": "Paper Towels", "funding_source": "equal_split", "sync_ha_todo": False},
        )
        assert r_cons2.status_code == 201
        cons2_id = r_cons2.json()["id"]

        r_bought_kiosk = await portal.post(
            f"/api/v1/consumables/{cons2_id}/bought",
            headers=kiosk_hdr,
            json={
                "bought_by_resident_id": bob_id,
                "amount_cents": 800,
                "funding_source": "equal_split",
            },
        )
        assert r_bought_kiosk.status_code == 202
        assert r_bought_kiosk.json()["status"] == "PENDING"

        # Kiosk forbidden on chore skip/swap
        open_occs = [
            o
            for o in (await ing.get("/api/v1/chores/occurrences", headers=alice_hdr)).json()
            if o["status"] != "COMPLETED"
        ]
        assert len(open_occs) >= 1
        next_occ = open_occs[0]
        assert (
            await portal.post(
                f"/api/v1/chores/occurrences/{next_occ['id']}/skip",
                headers=kiosk_hdr,
                json={"mode": "snooze_4h"},
            )
        ).status_code == 403

        # Bob sees pending confirmation on :8099 and confirms it
        r_pend = await ing.get("/api/v1/actions/pending", headers=bob_hdr)
        assert r_pend.status_code == 200
        assert len(r_pend.json()) == 1
        action_id = r_pend.json()[0]["id"]
        r_res = await ing.post(
            f"/api/v1/actions/{action_id}/resolve",
            headers=bob_hdr,
            json={"resolution": "confirm", "selected_action_id": "confirm"},
        )
        assert r_res.status_code == 200
        assert r_res.json()["status"] == "RESOLVED"

        # 3. Anonymous poll (zero resident_id in poll_votes)
        r_poll = await ing.post(
            "/api/v1/polls",
            headers=alice_hdr,
            json={
                "title": "New Vacuum Brand",
                "ballot_type": "anonymous_ballot",
                "options": ["Miele", "Dyson"],
                "closes_at": "2026-12-31T23:59:59Z",
            },
        )
        assert r_poll.status_code == 201
        poll = r_poll.json()
        opt0 = poll["options"][0]["option_id"]
        assert (
            await ing.post(
                f"/api/v1/polls/{poll['id']}/vote", headers=alice_hdr, json={"option_id": opt0}
            )
        ).status_code == 200
        assert (
            await ing.post(
                f"/api/v1/polls/{poll['id']}/vote", headers=bob_hdr, json={"option_id": opt0}
            )
        ).status_code == 200
        r_closed = await ing.post(f"/api/v1/polls/{poll['id']}/close", headers=alice_hdr)
        assert r_closed.status_code == 200
        assert r_closed.json()["status"] == "CLOSED"
        with db.raw_connection() as conn:
            non_null_voters = conn.execute(
                "SELECT COUNT(*) AS cnt FROM poll_votes WHERE poll_id = ? AND resident_id IS NOT NULL;",
                (poll["id"],),
            ).fetchone()
            assert non_null_voters is not None
            assert int(non_null_voters["cnt"]) == 0

        # 4. Maintenance ticket + ReportLab Landlord Escalation PDF
        r_maint = await ing.post(
            "/api/v1/maintenance",
            headers=bob_hdr,
            json={
                "title": "Leaking kitchen tap",
                "description": "Steady drip under sink",
                "category": "plumbing",
                "location": "Kitchen",
                "severity": "high",
            },
        )
        assert r_maint.status_code == 201
        ticket_id = r_maint.json()["id"]
        r_entry = await ing.post(
            f"/api/v1/maintenance/{ticket_id}/entries",
            headers=alice_hdr,
            data={"note": "Bucket placed underneath, plumber quote requested."},
        )
        assert r_entry.status_code == 201
        r_pdf = await ing.get(f"/api/v1/maintenance/{ticket_id}/landlord-packet", headers=alice_hdr)
        assert r_pdf.status_code == 200
        assert r_pdf.headers["content-type"] == "application/pdf"
        assert r_pdf.content.startswith(b"%PDF-")

        # 5. Tokenized .ics calendar feed
        r_cal = await ing.post(
            "/api/v1/calendar/events",
            headers=alice_hdr,
            json={
                "title": "House Dinner",
                "event_type": "gathering",
                "starts_at": "2026-07-10T18:00:00Z",
                "ends_at": "2026-07-10T21:00:00Z",
                "visibility": "HOUSE",
            },
        )
        assert r_cal.status_code == 201
        r_sub = await ing.post("/api/v1/calendar/subscriptions", headers=alice_hdr, json={})
        assert r_sub.status_code == 201
        feed_url = r_sub.json()["feed_url"]

        r_ics = await portal.get(feed_url)
        assert r_ics.status_code == 200
        assert r_ics.headers["content-type"].startswith("text/calendar")
        assert "BEGIN:VCALENDAR" in r_ics.text
        assert "House Dinner" in r_ics.text

        # 6. :8097 Core Integration endpoints (all 13 operations + IP/Bearer enforcement)
        assert (await core.get("/api/v1/health")).status_code == 200
        assert (
            await core.get("/api/v1/integration/bootstrap", headers=core_hdr)
        ).status_code == 200
        assert (
            await core.get("/api/v1/integration/energy-backfill", headers=core_hdr)
        ).status_code == 200
        r_assist = await core.post(
            "/api/v1/integration/assist-query",
            headers=core_hdr,
            json={"intent": "who_owes_money", "ha_user_id": "ha-owner-1", "slots": {}},
        )
        assert r_assist.status_code == 200
        assert r_assist.json()["handled"] is True
        assert (await core.get("/api/v1/bills", headers=core_hdr)).status_code == 200
        assert (await core.get("/api/v1/residents", headers=core_hdr)).status_code == 200
        assert (await core.get("/api/v1/ledger/balances", headers=core_hdr)).status_code == 200
        assert (await core.get("/api/v1/chores", headers=core_hdr)).status_code == 200
        assert (await core.get("/api/v1/chores/occurrences", headers=core_hdr)).status_code == 200
        assert (
            await core.post(
                f"/api/v1/chores/occurrences/{next_occ['id']}/complete",
                headers=core_hdr,
                json={"completed_by_resident_id": bob_id, "channel": "assist"},
            )
        ).status_code == 200
        assert (await core.get("/api/v1/consumables", headers=core_hdr)).status_code == 200
        assert (
            await core.post(
                "/api/v1/consumables",
                headers=core_hdr,
                json={"name": "Coffee Beans", "sync_ha_todo": False},
            )
        ).status_code == 201
        assert (await core.get("/api/v1/calendar/events", headers=core_hdr)).status_code == 200

        # Missing Bearer fails 401; wrong peer IP fails 403
        assert (await core.get("/api/v1/integration/bootstrap")).status_code == 401
        async with AsyncClient(
            transport=ASGITransport(app=core_app, client=("172.30.32.2", 52001)),
            base_url="http://core.local",
            headers=core_hdr,
        ) as bad_core:
            assert (await bad_core.get("/api/v1/integration/bootstrap")).status_code == 403


@pytest.mark.asyncio
async def test_e2e_frontend_dist_spa_ingress_templating_and_portal_csp(
    tmp_path: Path, ha_auth_cache: HaCoreAuthCache
) -> None:
    assert (FRONTEND_DIST_DIR / "index.html").is_file(), "frontend/dist/index.html must exist"

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    opts = RuntimeOptions(
        data_dir=data_dir,
        database_url=f"sqlite:///{data_dir / 'sharehouse.db'}",
        vault_db_path=data_dir / "vault.db",
        master_key_path=data_dir / ".master.key",
        attachments_dir=data_dir / "attachments",
        backup_dir=data_dir / "backup",
        bank_imports_dir=tmp_path / "share" / "bank_imports",
        vendor_templates_dir=tmp_path / "config" / "vendor_templates",
        static_dir=FRONTEND_DIST_DIR,
        external_portal_enabled=True,
        core_integration_enabled=True,
    )
    registry, cache, limiter = build_shared_runtime(opts, auth_cache=ha_auth_cache)
    try:
        ingress_app = create_ingress_app(
            options=opts, registry=registry, auth_cache=cache, rate_limiter=limiter
        )
        portal_app = create_portal_app(
            options=opts, registry=registry, auth_cache=cache, rate_limiter=limiter
        )

        # Bootstrap admin so ingress requests succeed
        async with AsyncClient(
            transport=ASGITransport(app=ingress_app, client=INGRESS_CLIENT),
            base_url="http://ingress.local",
        ) as ing:
            r_boot = await ing.post(
                "/api/v1/auth/bootstrap",
                headers={"X-Remote-User-Id": "ha-owner-1"},
                json={
                    "house_name": "SPA House",
                    "default_currency": "AUD",
                    "timezone": "Australia/Sydney",
                    "vacancy_policy": "absorb_by_active",
                },
            )
            assert r_boot.status_code == 201

            # 1. Valid X-Ingress-Path templated into frontend/dist/index.html & SPA history fallback
            hdrs = {"X-Remote-User-Id": "ha-owner-1", "X-Ingress-Path": VALID_INGRESS_PATH}
            for spa_path in ("/", "/bills/review", "/banking/quarantine"):
                r_spa = await ing.get(spa_path, headers=hdrs)
                assert r_spa.status_code == 200
                assert r_spa.headers["cache-control"] == "private, no-store"
                assert f'<meta name="ingress-path" content="{VALID_INGRESS_PATH}"' in r_spa.text
                assert "./assets/" in r_spa.text
                assert '"/assets/' not in r_spa.text

            # Verify compiled Vite JS asset is served from frontend/dist/assets/
            m = re.search(r'src="(\./assets/[^"]+)"', r_spa.text)
            assert m is not None
            asset_url = m.group(1).lstrip(".")
            r_asset = await ing.get(asset_url, headers=hdrs)
            assert r_asset.status_code == 200
            assert len(r_asset.content) > 1000

            # 2. XSS / path-traversal X-Ingress-Path rejected 400
            r_xss = await ing.get(
                "/",
                headers={
                    "X-Remote-User-Id": "ha-owner-1",
                    "X-Ingress-Path": '/api/hassio_ingress/bad"><script>alert(1)</script>',
                },
            )
            assert r_xss.status_code == 400

            # 3. Dynamic Ingress manifest.webmanifest
            r_man = await ing.get("/manifest.webmanifest", headers=hdrs)
            assert r_man.status_code == 200
            assert r_man.headers["service-worker-allowed"] == "/"
            assert r_man.headers["cache-control"] == "private, no-store"
            man_json = r_man.json()
            assert man_json["start_url"] == f"{VALID_INGRESS_PATH}/"
            assert man_json["scope"] == f"{VALID_INGRESS_PATH}/"

        # 4. :8098 External Portal strips X-Ingress-Path, renders "", enforces hardened CSP
        async with AsyncClient(
            transport=ASGITransport(app=portal_app, client=PORTAL_CLIENT),
            base_url="https://portal.example",
        ) as portal:
            r_por_spa = await portal.get(
                "/kiosk",
                headers={
                    "X-Remote-User-Id": "ha-owner-1",
                    "X-Ingress-Path": VALID_INGRESS_PATH,
                },
            )
            assert r_por_spa.status_code == 200
            assert r_por_spa.headers["cache-control"] == "private, no-store"
            assert '<meta name="ingress-path" content=""' in r_por_spa.text
            assert (
                r_por_spa.headers["content-security-policy"]
                == "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'self'"
            )
            assert r_por_spa.headers["x-content-type-options"] == "nosniff"
            assert r_por_spa.headers["referrer-policy"] == "no-referrer"

            r_por_man = await portal.get(
                "/manifest.webmanifest",
                headers={"X-Ingress-Path": VALID_INGRESS_PATH},
            )
            assert r_por_man.status_code == 200
            assert r_por_man.headers["service-worker-allowed"] == "/"
            assert r_por_man.json()["start_url"] == "/"
            assert r_por_man.json()["scope"] == "/"
    finally:
        registry.db.close()
        registry.vault.checkpoint_truncate()
