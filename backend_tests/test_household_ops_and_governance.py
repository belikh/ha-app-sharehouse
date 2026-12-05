"""Comprehensive tests for M5 household ops, governance, kiosk, residents & outbound digests."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from sharehouse.contracts import LedgerServiceProtocol, ServiceRegistry
from sharehouse.db.engine import begin_immediate
from sharehouse.ops.digest_mailer import (
    build_per_bill_digest,
    build_weekly_digest,
    send_bill_approved_digests,
    send_weekly_digests,
)
from sharehouse.security.auth_portal import sha256_hex

INGRESS_CLIENT = ("172.30.32.2", 50000)
PORTAL_CLIENT = ("198.51.100.10", 51000)
VALID_INGRESS_PATH = "/api/hassio_ingress/abcdef1234567890"


class _FakeLedger(LedgerServiceProtocol):
    def __init__(self) -> None:
        self.consumable_calls: list[dict[str, Any]] = []

    def post_bill_approval(
        self, conn: sqlite3.Connection, bill_id: str, actor_user_id: str, auth_channel: str
    ) -> str:
        return "je_fake_bill"

    def reverse_and_replace_bill(
        self,
        conn: sqlite3.Connection,
        old_bill_id: str,
        new_bill_id: str,
        actor_user_id: str,
        auth_channel: str,
    ) -> tuple[str, str]:
        return ("je_rev", "je_new")

    def post_payment_inflow(self, conn: sqlite3.Connection, **kwargs: Any) -> str:
        return "je_inflow"

    def post_vendor_payment(self, conn: sqlite3.Connection, **kwargs: Any) -> str:
        return "je_vendor"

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
    ) -> str:
        self.consumable_calls.append(
            {
                "consumable_id": consumable_id,
                "bought_by_resident_id": bought_by_resident_id,
                "amount_cents": amount_cents,
                "funding_source": funding_source,
            }
        )
        # Insert real minimal balanced journal_entry so FK consumable_purchases.journal_entry_id holds
        je_id = f"je_cons_{len(self.consumable_calls)}"
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        num_row = conn.execute(
            "SELECT COALESCE(MAX(entry_number), 0) + 1 AS n FROM journal_entries WHERE house_id = ?;",
            (house_id,),
        ).fetchone()
        num = int(num_row["n"]) if num_row else 1
        conn.execute(
            """
            INSERT INTO journal_entries (
                id, house_id, entry_number, entry_type, is_posted,
                idempotency_key, currency, base_currency, fx_numerator, fx_denominator,
                effective_date, posted_at_utc, created_by_ha_user_id, memo
            ) VALUES (?, ?, ?, 'KITTY_SPEND', 0, ?, ?, ?, 1, 1, ?, ?, ?, ?);
            """,
            (
                je_id,
                house_id,
                num,
                idempotency_key or f"idem_{je_id}",
                currency,
                currency,
                effective_date,
                now_iso,
                actor_user_id,
                memo,
            ),
        )
        conn.execute(
            """
            INSERT INTO ledger_lines (id, journal_entry_id, account_code, resident_id, debit_cents, credit_cents)
            VALUES (?, ?, '5090', NULL, ?, 0);
            """,
            (f"ll_d_{je_id}", je_id, amount_cents),
        )
        conn.execute(
            """
            INSERT INTO ledger_lines (id, journal_entry_id, account_code, resident_id, debit_cents, credit_cents)
            VALUES (?, ?, '1100', ?, 0, ?);
            """,
            (f"ll_c_{je_id}", je_id, bought_by_resident_id, amount_cents),
        )
        conn.execute("UPDATE journal_entries SET is_posted = 1 WHERE id = ?;", (je_id,))
        return je_id

    def get_resident_balances(
        self, conn: sqlite3.Connection, house_id: str = "default"
    ) -> dict[str, int]:
        return {}


async def _bootstrap_household(bundle: dict[str, Any]) -> dict[str, Any]:
    ingress_app = bundle["ingress_app"]
    registry: ServiceRegistry = bundle["registry"]
    transport = ASGITransport(app=ingress_app, client=INGRESS_CLIENT)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/auth/bootstrap",
            headers={
                "X-Remote-User-Id": "ha-owner-1",
                "X-Remote-User-Display-Name": "Alice",
                "X-Ingress-Path": VALID_INGRESS_PATH,
            },
            json={
                "house_name": "42 Maple St",
                "default_currency": "AUD",
                "timezone": "Australia/Sydney",
                "vacancy_policy": "absorb_by_active",
            },
        )
        assert resp.status_code == 201
        alice = resp.json()

        # Seed a room, house payment info, and bin schedule
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with registry.db.raw_connection() as conn, begin_immediate(conn):
            conn.execute(
                """
                UPDATE house_settings
                   SET house_payid_type = 'email',
                       house_payid_value = 'house42@example.com',
                       house_bsb = '633-123',
                       house_account_number = '123456789',
                       bin_schedule_json = '["Yellow Recycling","Red Waste"]',
                       wifi_ssid = 'MapleGuest5G',
                       landlord_name = 'Jane Landlord',
                       landlord_email = 'landlord@example.com'
                 WHERE house_id = 'default';
                """
            )
            conn.execute(
                """
                INSERT INTO rooms (id, house_id, name, weight_milli, is_active, created_at, updated_at)
                VALUES ('room_1', 'default', 'Master', 1000, 1, ?, ?),
                       ('room_2', 'default', 'Standard', 1000, 1, ?, ?),
                       ('room_3', 'default', 'Guest', 1000, 1, ?, ?);
                """,
                (now_iso, now_iso, now_iso, now_iso, now_iso, now_iso),
            )
            conn.execute(
                """
                INSERT INTO occupancies (
                    id, house_id, resident_id, room_id, move_in_date,
                    bond_amount_cents, bond_custodian, prepaid_rent_cents, created_at, updated_at
                ) VALUES ('occ_alice', 'default', ?, 'room_1', '2026-01-01', 100000, 'statutory_authority', 0, ?, ?);
                """,
                (alice["resident_id"], now_iso, now_iso),
            )

        # Create Bob (HA member), Sam (low-tech no-HA member), and Gia (guest)
        r_bob = await client.post(
            "/api/v1/residents",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={
                "ha_user_id": "ha-member-1",
                "display_name": "Bob",
                "full_name": "Bob Member",
                "email": "bob@example.com",
                "role": "member",
                "room_id": "room_2",
                "move_in_date": "2026-01-01",
                "bond_amount_cents": 100000,
                "bond_custodian": "statutory_authority",
                "prepaid_rent_cents": 0,
            },
        )
        assert r_bob.status_code == 201
        bob = r_bob.json()

        r_sam = await client.post(
            "/api/v1/residents",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={
                "ha_user_id": None,
                "display_name": "Sam",
                "full_name": "Sam LowTech",
                "email": "sam@example.com",
                "role": "member",
                "room_id": "room_2",
                "move_in_date": "2026-01-01",
            },
        )
        assert r_sam.status_code == 201
        sam = r_sam.json()

        guest_exp = (datetime.now(UTC) + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        r_gia = await client.post(
            "/api/v1/residents",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={
                "ha_user_id": "ha-unlinked-1",
                "display_name": "Gia",
                "full_name": "Gia Guest",
                "role": "guest",
                "expires_at": guest_exp,
                "room_id": "room_3",
                "move_in_date": "2026-04-01",
            },
        )
        assert r_gia.status_code == 201
        gia = r_gia.json()

    return {"alice": alice, "bob": bob, "sam": sam, "gia": gia}


@pytest.mark.asyncio
async def test_residents_onboarding_pack_and_6_step_offboarding(
    runtime_bundle: dict[str, Any],
) -> None:
    residents = await _bootstrap_household(runtime_bundle)
    bob_id = residents["bob"]["id"]
    sam_id = residents["sam"]["id"]
    ingress_app = runtime_bundle["ingress_app"]
    registry: ServiceRegistry = runtime_bundle["registry"]

    transport = ASGITransport(app=ingress_app, client=INGRESS_CLIENT)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Member cannot escalate own role
        esc = await client.patch(
            f"/api/v1/residents/{bob_id}",
            headers={"X-Remote-User-Id": "ha-member-1"},
            json={"role": "admin"},
        )
        assert esc.status_code == 403

        # Member can update own display_name & away mode (verified on ResidentDTO)
        self_upd = await client.patch(
            f"/api/v1/residents/{bob_id}",
            headers={"X-Remote-User-Id": "ha-member-1"},
            json={"display_name": "Bobby", "away_mode_active": True},
        )
        assert self_upd.status_code == 200
        assert self_upd.json()["display_name"] == "Bobby"
        assert self_upd.json()["away_mode_active"] is True

        self_upd2 = await client.patch(
            f"/api/v1/residents/{bob_id}",
            headers={"X-Remote-User-Id": "ha-member-1"},
            json={"away_mode_active": False},
        )
        assert self_upd2.status_code == 200
        assert self_upd2.json()["away_mode_active"] is False

        # Onboarding pack JSON + PDF
        pack_json = await client.get(
            f"/api/v1/residents/{sam_id}/onboarding-pack?format=json",
            headers={"X-Remote-User-Id": "ha-owner-1"},
        )
        assert pack_json.status_code == 200
        assert pack_json.json()["house_name"] == "42 Maple St"
        assert pack_json.json()["wifi_ssid"] == "MapleGuest5G"

        pack_pdf = await client.get(
            f"/api/v1/residents/{sam_id}/onboarding-pack?format=pdf",
            headers={"X-Remote-User-Id": "ha-owner-1"},
        )
        assert pack_pdf.status_code == 200
        assert pack_pdf.headers["content-type"].startswith("application/pdf")
        assert pack_pdf.content.startswith(b"%PDF-")

        # Seed a portal session + privacy opt-in for Bob, then offboard Bob
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        later_iso = (datetime.now(UTC) + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with registry.db.raw_connection() as conn, begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO external_sessions (
                    id, resident_id, session_token_sha256, csrf_token_sha256,
                    auth_method, last_seen_at, idle_expires_at, absolute_expires_at, created_at
                ) VALUES ('sess_bob', ?, ?, ?, 'magic_link', ?, ?, ?, ?);
                """,
                (
                    bob_id,
                    sha256_hex("raw-sess-bob"),
                    sha256_hex("raw-csrf-bob"),
                    now_iso,
                    later_iso,
                    later_iso,
                    now_iso,
                ),
            )
            conn.execute(
                "UPDATE resident_privacy_settings SET presence_away_opt_in = 1 WHERE resident_id = ?;",
                (bob_id,),
            )

        off = await client.post(
            f"/api/v1/residents/{bob_id}/offboard",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={
                "move_out_date": "2026-04-15",
                "revocation_checklist": {
                    "ha_user_removed": True,
                    "external_sessions_revoked": True,
                    "smart_lock_revoked": True,
                    "wifi_rotated": True,
                    "bank_authority_updated": True,
                    "keys_returned": True,
                },
            },
        )
        assert off.status_code == 200
        assert off.json()["role"] == "former_tenant"
        assert off.json()["occupancies"][0]["move_out_date"] == "2026-04-15"

        with registry.db.raw_connection() as conn:
            sess = conn.execute(
                "SELECT revoked_at FROM external_sessions WHERE id = 'sess_bob';"
            ).fetchone()
            assert sess is not None and sess["revoked_at"] is not None
            priv = conn.execute(
                "SELECT presence_away_opt_in FROM resident_privacy_settings WHERE resident_id = ?;",
                (bob_id,),
            ).fetchone()
            assert priv is not None and int(priv["presence_away_opt_in"]) == 0


@pytest.mark.asyncio
async def test_chores_rotation_fairness_swap_compensation_and_thanks(
    runtime_bundle: dict[str, Any],
) -> None:
    residents = await _bootstrap_household(runtime_bundle)
    alice_id = residents["alice"]["resident_id"]
    bob_id = residents["bob"]["id"]
    sam_id = residents["sam"]["id"]
    ingress_app = runtime_bundle["ingress_app"]

    transport = ASGITransport(app=ingress_app, client=INGRESS_CLIENT)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Create round-robin chore
        c_resp = await client.post(
            "/api/v1/chores",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={
                "name": "Put Bins Out",
                "effort_points": 2,
                "assignment_mode": "round_robin",
                "recurrence_rrule": "FREQ=WEEKLY;INTERVAL=1",
                "rotation_order": [alice_id, bob_id, sam_id],
            },
        )
        assert c_resp.status_code == 201
        chore = c_resp.json()

        occ_resp = await client.get(
            "/api/v1/chores/occurrences",
            headers={"X-Remote-User-Id": "ha-owner-1"},
        )
        assert occ_resp.status_code == 200
        occ1 = occ_resp.json()[0]
        assert occ1["assigned_resident_id"] == alice_id
        assert occ1["status"] == "DUE"

        # 2. Snooze 4h
        snooze = await client.post(
            f"/api/v1/chores/occurrences/{occ1['id']}/skip",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={"mode": "snooze_4h"},
        )
        assert snooze.status_code == 200
        assert snooze.json()["status"] == "SNOOZED"

        # 3. Request swap -> Bob accepts -> swaps current AND compensates next slot!
        swap_req = await client.post(
            f"/api/v1/chores/occurrences/{occ1['id']}/swap",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={"action": "request", "target_resident_id": bob_id, "note": "Late shift"},
        )
        assert swap_req.status_code == 200
        assert swap_req.json()["status"] == "SWAP_REQUESTED"

        swap_acc = await client.post(
            f"/api/v1/chores/occurrences/{occ1['id']}/swap",
            headers={"X-Remote-User-Id": "ha-member-1"},
            json={"action": "accept"},
        )
        assert swap_acc.status_code == 200
        assert swap_acc.json()["status"] == "SWAPPED"
        assert swap_acc.json()["assigned_resident_id"] == bob_id

        # Complete occ1 as Bob (with Idempotency-Key)
        idem = "11111111-1111-4111-8111-111111111111"
        comp = await client.post(
            f"/api/v1/chores/occurrences/{occ1['id']}/complete",
            headers={"X-Remote-User-Id": "ha-member-1", "Idempotency-Key": idem},
            json={"channel": "ingress_ui"},
        )
        assert comp.status_code == 200
        assert comp.json()["status"] == "COMPLETED"

        # Replay with same Idempotency-Key returns 200 without 409 conflict
        comp_replay = await client.post(
            f"/api/v1/chores/occurrences/{occ1['id']}/complete",
            headers={"X-Remote-User-Id": "ha-member-1", "Idempotency-Key": idem},
            json={"channel": "ingress_ui"},
        )
        assert comp_replay.status_code == 200

        # Alice sends peer Thank You!
        thank = await client.post(
            f"/api/v1/chores/occurrences/{occ1['id']}/thank",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={"emoji": "🙌", "note": "Cheers Bob!"},
        )
        assert thank.status_code == 201
        assert thank.json()["emoji"] == "🙌"

        # Verify compensated slot exists for Alice and fairness sums to 10000 bps
        occ_all = (
            await client.get(
                "/api/v1/chores/occurrences", headers={"X-Remote-User-Id": "ha-owner-1"}
            )
        ).json()
        assert any(
            o["assigned_resident_id"] == alice_id and o["status"] == "SCHEDULED" for o in occ_all
        )

        fair = await client.get(
            "/api/v1/chores/fairness", headers={"X-Remote-User-Id": "ha-owner-1"}
        )
        assert fair.status_code == 200
        total_bps = sum(r["share_bps"] for r in fair.json()["residents"])
        assert total_bps == 10000

        # Create effort_normalized_least_done chore -> should NOT pick Bob (who has 2 pts)
        c2 = await client.post(
            "/api/v1/chores",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={
                "name": "Clean Bathroom",
                "effort_points": 4,
                "assignment_mode": "effort_normalized_least_done",
                "schedule_type": "after_completion",
                "after_completion_days": 14,
            },
        )
        assert c2.status_code == 201
        occs_after = (
            await client.get(
                "/api/v1/chores/occurrences", headers={"X-Remote-User-Id": "ha-owner-1"}
            )
        ).json()
        c2_occ = [o for o in occs_after if o["chore_id"] == c2.json()["id"]][0]
        assert c2_occ["assigned_resident_id"] != bob_id

        # Delete chore (admin only)
        del_m = await client.delete(
            f"/api/v1/chores/{chore['id']}", headers={"X-Remote-User-Id": "ha-member-1"}
        )
        assert del_m.status_code == 403
        del_a = await client.delete(
            f"/api/v1/chores/{chore['id']}", headers={"X-Remote-User-Id": "ha-owner-1"}
        )
        assert del_a.status_code == 204


@pytest.mark.asyncio
async def test_consumables_kiosk_guardrails_and_privacy_lock(
    runtime_bundle: dict[str, Any],
) -> None:
    residents = await _bootstrap_household(runtime_bundle)
    bob_id = residents["bob"]["id"]
    ingress_app = runtime_bundle["ingress_app"]
    portal_app = runtime_bundle["portal_app"]
    registry: ServiceRegistry = runtime_bundle["registry"]

    fake_ledger = _FakeLedger()
    registry.ledger = fake_ledger

    # Provision a Kiosk Bearer token in vault
    kiosk_token = "kiosk-kitchen-tablet-token-secret-123456"
    registry.vault.create_secret(
        category="portal_signing",
        label="kiosk: Kitchen Kiosk Token",
        plaintext_value=kiosk_token,
        secret_id="kiosk_1",
    )

    ing_transport = ASGITransport(app=ingress_app, client=INGRESS_CLIENT)
    por_transport = ASGITransport(app=portal_app, client=PORTAL_CLIENT)

    async with (
        AsyncClient(transport=ing_transport, base_url="http://test") as ing_client,
        AsyncClient(transport=por_transport, base_url="http://test") as por_client,
    ):
        # Create a chore and an announcement and an urgent maintenance ticket
        await ing_client.post(
            "/api/v1/chores",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={"name": "Wipe Benches", "effort_points": 2, "assignment_mode": "claimable_pool"},
        )
        await ing_client.post(
            "/api/v1/announcements",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={
                "title": "Rent Insp Thu",
                "body_markdown": "10am sharp",
                "is_pinned": True,
                "show_on_kiosk": True,
            },
        )
        await ing_client.post(
            "/api/v1/maintenance",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={
                "title": "Leaking tap",
                "description": "Kitchen mixer drips",
                "category": "plumbing",
                "location": "Kitchen",
                "severity": "urgent",
            },
        )

        # Create consumables
        c1 = (
            await ing_client.post(
                "/api/v1/consumables",
                headers={"X-Remote-User-Id": "ha-owner-1"},
                json={
                    "name": "Dish Soap",
                    "stock_qty": 2.0,
                    "min_stock_qty": 1.0,
                    "par_level_qty": 3.0,
                    "barcode_ean": "9300675024235",
                    "cost_mode": "who_bought_last",
                    "funding_source": "equal_split",
                },
            )
        ).json()

        # Consume stock -> drops to 1.0 <= min_stock_qty -> status = NEEDED
        cons_res = await ing_client.post(
            f"/api/v1/consumables/{c1['id']}/consume",
            headers={"X-Remote-User-Id": "ha-member-1"},
            json={"delta_qty": 1.0},
        )
        assert cons_res.status_code == 200
        assert cons_res.json()["status"] == "NEEDED"

        # StrictInt rejects float amount_cents on bought
        bad_float = await ing_client.post(
            f"/api/v1/consumables/{c1['id']}/bought",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={"funding_source": "equal_split", "amount_cents": 12.0},
        )
        assert bad_float.status_code == 422

        # Kiosk summary (Privacy Lock ON, zero individual balances)
        kiosk_hdrs = {"Authorization": f"Bearer {kiosk_token}"}
        ks = await por_client.get("/api/v1/kiosk/summary", headers=kiosk_hdrs)
        assert ks.status_code == 200
        ks_data = ks.json()
        assert ks_data["privacy_lock_active"] is True
        assert ks_data["tonights_bins"] == ["Yellow Recycling", "Red Waste"]
        assert ks_data["urgent_maintenance_count"] == 1
        assert len(ks_data["needed_consumables"]) == 1
        assert "resident_balances" not in ks_data

        # Kiosk disallowed on swap/skip/maintenance
        occs = (
            await ing_client.get(
                "/api/v1/chores/occurrences", headers={"X-Remote-User-Id": "ha-owner-1"}
            )
        ).json()
        occ_id = occs[0]["id"]
        assert (
            await por_client.post(
                f"/api/v1/chores/occurrences/{occ_id}/swap",
                headers=kiosk_hdrs,
                json={"action": "request"},
            )
        ).status_code == 403
        assert (
            await por_client.post(
                f"/api/v1/chores/occurrences/{occ_id}/skip",
                headers=kiosk_hdrs,
                json={"mode": "snooze_4h"},
            )
        ).status_code == 403
        assert (await por_client.get("/api/v1/maintenance", headers=kiosk_hdrs)).status_code == 403

        # Kiosk financial Bought It queues 202 into pending_action_queue (NO ledger post!)
        kiosk_bought = await por_client.post(
            f"/api/v1/consumables/{c1['id']}/bought",
            headers=kiosk_hdrs,
            json={
                "bought_by_resident_id": bob_id,
                "funding_source": "equal_split",
                "amount_cents": 1850,
            },
        )
        assert kiosk_bought.status_code == 202
        assert kiosk_bought.json()["status"] == "PENDING"
        assert len(fake_ledger.consumable_calls) == 0

        # Kiosk turn_rotation_no_ledger completes immediately (200 OK)
        kiosk_turn = await por_client.post(
            f"/api/v1/consumables/{c1['id']}/bought",
            headers=kiosk_hdrs,
            json={"bought_by_resident_id": bob_id, "funding_source": "turn_rotation_no_ledger"},
        )
        assert kiosk_turn.status_code == 200
        assert kiosk_turn.json()["status"] == "IN_STOCK"

        # Authenticated resident Bought It with amount_cents > 0 posts to ledger
        res_bought = await ing_client.post(
            f"/api/v1/consumables/{c1['id']}/bought",
            headers={"X-Remote-User-Id": "ha-member-1"},
            json={"funding_source": "equal_split", "amount_cents": 1500, "purchased_qty": 2.0},
        )
        assert res_bought.status_code == 200
        assert len(fake_ledger.consumable_calls) == 1
        assert fake_ledger.consumable_calls[0]["amount_cents"] == 1500

        # Barcode scan
        bc = await por_client.post(
            "/api/v1/consumables/scan-barcode",
            headers=kiosk_hdrs,
            json={"barcode_ean": "9300675024235", "action": "mark_needed"},
        )
        assert bc.status_code == 200
        assert bc.json()["status"] == "NEEDED"


@pytest.mark.asyncio
async def test_maintenance_polls_rules_calendar_ics_meals_assets_and_digests(
    runtime_bundle: dict[str, Any],
) -> None:
    residents = await _bootstrap_household(runtime_bundle)
    alice_id = residents["alice"]["resident_id"]
    sam_id = residents["sam"]["id"]
    ingress_app = runtime_bundle["ingress_app"]
    portal_app = runtime_bundle["portal_app"]
    registry: ServiceRegistry = runtime_bundle["registry"]

    ing_transport = ASGITransport(app=ingress_app, client=INGRESS_CLIENT)
    por_transport = ASGITransport(app=portal_app, client=PORTAL_CLIENT)

    async with (
        AsyncClient(transport=ing_transport, base_url="http://test") as ing,
        AsyncClient(transport=por_transport, base_url="http://test") as por,
    ):
        # 1. Maintenance + photo timeline + Landlord PDF packet
        t_resp = await ing.post(
            "/api/v1/maintenance",
            headers={"X-Remote-User-Id": "ha-member-1"},
            json={
                "title": "Oven element broken",
                "description": "Top grill element sparked",
                "category": "appliance",
                "location": "Kitchen",
                "severity": "high",
            },
        )
        assert t_resp.status_code == 201
        tid = t_resp.json()["id"]

        tiny_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        ent_resp = await ing.post(
            f"/api/v1/maintenance/{tid}/entries",
            headers={"X-Remote-User-Id": "ha-member-1"},
            data={"note": "Photo of element"},
            files={"photo": ("oven.png", tiny_png, "image/png")},
        )
        assert ent_resp.status_code == 201
        assert len(ent_resp.json()["timeline"]) == 2

        # Only admin can export Landlord Escalation PDF
        assert (
            await ing.get(
                f"/api/v1/maintenance/{tid}/landlord-packet",
                headers={"X-Remote-User-Id": "ha-member-1"},
            )
        ).status_code == 403
        pdf_resp = await ing.get(
            f"/api/v1/maintenance/{tid}/landlord-packet",
            headers={"X-Remote-User-Id": "ha-owner-1"},
        )
        assert pdf_resp.status_code == 200
        assert pdf_resp.content.startswith(b"%PDF-")

        # 2. Anonymous ballot poll: detached poll_participations vs poll_votes + quorum + tie-break
        p_resp = await ing.post(
            "/api/v1/polls",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={
                "title": "Approve new housemate Taylor?",
                "ballot_type": "anonymous_ballot",
                "options": ["Yes", "No"],
                "quorum_bps": 5000,
                "tie_break_rule": "status_quo_wins",
                "closes_at": (datetime.now(UTC) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )
        assert p_resp.status_code == 201
        poll_id = p_resp.json()["id"]

        # Alice votes Yes, Bob votes No -> 2/3 = 66.6% >= 50% quorum, 1-1 tie -> status_quo_wins
        v1 = await ing.post(
            f"/api/v1/polls/{poll_id}/vote",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={"option_id": "opt_1"},
        )
        assert v1.status_code == 200
        # Double vote blocked 409
        v1_dup = await ing.post(
            f"/api/v1/polls/{poll_id}/vote",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={"option_id": "opt_2"},
        )
        assert v1_dup.status_code == 409
        v2 = await ing.post(
            f"/api/v1/polls/{poll_id}/vote",
            headers={"X-Remote-User-Id": "ha-member-1"},
            json={"option_id": "opt_2"},
        )
        assert v2.status_code == 200

        # Verify poll_votes has NULL resident_id on anonymous_ballot
        with registry.db.raw_connection() as conn:
            anon_rows = conn.execute(
                "SELECT resident_id FROM poll_votes WHERE poll_id = ?;", (poll_id,)
            ).fetchall()
            assert len(anon_rows) == 2
            assert all(r["resident_id"] is None for r in anon_rows)

        closed = await ing.post(
            f"/api/v1/polls/{poll_id}/close",
            headers={"X-Remote-User-Id": "ha-owner-1"},
        )
        assert closed.status_code == 200
        assert closed.json()["status"] == "CLOSED"
        assert closed.json()["quorum_met"] is True
        assert closed.json()["winning_option_id"] is None

        # 3. Versioned House Rules & Acknowledgements
        r_put = await ing.put(
            "/api/v1/house-rules",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={"title": "Maple St Rules", "body_markdown": "Quiet hours after 10pm."},
        )
        assert r_put.status_code == 200
        assert r_put.json()["version"] == 1
        r_ack = await ing.post(
            "/api/v1/house-rules/acknowledge",
            headers={"X-Remote-User-Id": "ha-member-1"},
        )
        assert r_ack.status_code == 200
        assert len(r_ack.json()["acknowledgements"]) == 1

        # 4. Calendar + Guest filtering + Tokenized .ics feed on :8098
        ev_priv = await ing.post(
            "/api/v1/calendar/events",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={
                "title": "House Meeting",
                "event_type": "gathering",
                "starts_at": "2026-05-01T18:00:00Z",
                "ends_at": "2026-05-01T19:00:00Z",
                "visibility": "HOUSE",
            },
        )
        assert ev_priv.status_code == 201
        ev_pub = await ing.post(
            "/api/v1/calendar/events",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={
                "title": "Quiet Hours",
                "event_type": "quiet_hours",
                "starts_at": "2026-05-01T22:00:00Z",
                "ends_at": "2026-05-02T07:00:00Z",
                "visibility": "PUBLIC_GUEST",
            },
        )
        assert ev_pub.status_code == 201

        guest_cal = await ing.get(
            "/api/v1/calendar/events", headers={"X-Remote-User-Id": "ha-unlinked-1"}
        )
        assert guest_cal.status_code == 200
        assert [e["title"] for e in guest_cal.json()] == ["Quiet Hours"]

        sub_resp = await ing.post(
            "/api/v1/calendar/subscriptions",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={"include_bills": True, "include_chores": True, "include_meals": True},
        )
        assert sub_resp.status_code == 201
        feed_url = sub_resp.json()["feed_url"]
        sub_id = sub_resp.json()["subscription"]["id"]

        ics_resp = await por.get(feed_url)
        assert ics_resp.status_code == 200
        assert "text/calendar" in ics_resp.headers["content-type"]
        assert "BEGIN:VCALENDAR" in ics_resp.text
        assert "House Meeting" in ics_resp.text

        await ing.delete(
            f"/api/v1/calendar/subscriptions/{sub_id}",
            headers={"X-Remote-User-Id": "ha-owner-1"},
        )
        assert (await por.get(feed_url)).status_code == 401

        # 5. Meal Plan -> Push Ingredients
        meal = (
            await ing.post(
                "/api/v1/meals",
                headers={"X-Remote-User-Id": "ha-owner-1"},
                json={
                    "meal_date": "2026-05-02",
                    "meal_slot": "dinner",
                    "title": "Taco Night",
                    "ingredients": ["Tortillas", "Black Beans"],
                },
            )
        ).json()
        pushed = await ing.post(
            f"/api/v1/meals/{meal['id']}/push-ingredients",
            headers={"X-Remote-User-Id": "ha-member-1"},
        )
        assert pushed.status_code == 200
        assert pushed.json()["added_count"] == 2

        # 6. Household Asset + Service Log advances next_service_due_at
        asset = (
            await ing.post(
                "/api/v1/assets",
                headers={"X-Remote-User-Id": "ha-owner-1"},
                json={
                    "name": "Espresso Machine",
                    "category": "kitchen",
                    "ownership_scope": "PERSONAL_BORROWABLE",
                    "owner_resident_id": alice_id,
                    "borrowing_policy": "ask_first",
                    "service_interval_days": 90,
                },
            )
        ).json()
        slog = await ing.post(
            f"/api/v1/assets/{asset['id']}/service-logs",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={"service_date": "2026-04-01", "summary": "Descaled", "cost_cents": 2500},
        )
        assert slog.status_code == 201
        asset_detail = (
            await ing.get(
                f"/api/v1/assets/{asset['id']}", headers={"X-Remote-User-Id": "ha-owner-1"}
            )
        ).json()
        assert asset_detail["next_service_due_at"] == "2026-06-30"
        assert len(asset_detail["service_logs"]) == 1

        # 7. Condition Reports & Inspection Checklists
        cond = await ing.post(
            "/api/v1/condition-reports",
            headers={"X-Remote-User-Id": "ha-member-1"},
            json={
                "report_type": "entry_condition",
                "area_label": "Living Room Wall",
                "condition_status": "pre_existing_defect",
                "notes": "Minor scuff near door",
            },
        )
        assert cond.status_code == 201

        chk = (
            await ing.post(
                "/api/v1/inspection-checklists",
                headers={"X-Remote-User-Id": "ha-owner-1"},
                json={
                    "title": "Routine Inspection Prep",
                    "items": [
                        {
                            "area_name": "Kitchen",
                            "task_description": "Oven wipe",
                            "effort_points": 3,
                        }
                    ],
                },
            )
        ).json()
        chk_item_id = chk["items"][0]["id"]
        tog = await ing.post(
            f"/api/v1/inspection-checklists/{chk['id']}/items/{chk_item_id}/toggle",
            headers={"X-Remote-User-Id": "ha-member-1"},
            json={"is_done": True, "claim": True},
        )
        assert tog.status_code == 200
        assert tog.json()["status"] == "COMPLETED"

        # 8. Outbound Email Digests (Per-bill with PDF + Weekly)
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        pdf_path = registry.options.resolved_attachments_dir / "bills/origin_apr.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_bytes = b"%PDF-1.4\n%%EOF\n"
        pdf_path.write_bytes(pdf_bytes)

        with registry.db.raw_connection() as conn, begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO bill_attachments (
                    id, filename, detected_mime_type, byte_size, content_sha256,
                    storage_rel_path, is_encrypted_pdf, unlock_status, created_at
                ) VALUES ('att_bill_1', 'origin_apr.pdf', 'application/pdf', ?, ?, 'bills/origin_apr.pdf', 0, 'NOT_ENCRYPTED', ?);
                """,
                (len(pdf_bytes), hashlib.sha256(pdf_bytes).hexdigest(), now_iso),
            )
            conn.execute(
                """
                INSERT INTO bills (
                    id, house_id, primary_attachment_id, vendor_name, category,
                    currency, base_currency, fx_numerator, fx_denominator,
                    issue_date, due_date, period_start, period_end,
                    new_charges_cents, previous_balance_cents, payments_received_cents,
                    adjustments_credits_cents, personal_excluded_cents, tax_cents, total_amount_due_cents,
                    meter_read_type, payment_method, extraction_tier, confidence_score,
                    validation_status, status, bpay_biller_code, bpay_crn, bpay_crn_type,
                    created_at, updated_at
                ) VALUES (
                    'bill_elec_1', 'default', 'att_bill_1', 'Origin Energy', 'electricity',
                    'AUD', 'AUD', 1, 1,
                    '2026-04-15', '2026-04-28', '2026-01-15', '2026-04-14',
                    25368, 18000, 0, 0, 0, 2306, 43368,
                    'actual', 'manual', 'template', 0.96,
                    'WARN', 'APPROVED', '12345', '99887766', 'fixed',
                    ?, ?
                );
                """,
                (now_iso, now_iso),
            )
            conn.execute(
                """
                INSERT INTO bill_splits (
                    id, bill_id, target_type, resident_id, occupied_days, total_period_days,
                    share_cents, cent_debt_delta_micro_units, status, due_date, created_at, updated_at
                ) VALUES ('bs_sam_1', 'bill_elec_1', 'RESIDENT', ?, 90, 90, 7047, 333333, 'OPEN', '2026-04-28', ?, ?);
                """,
                (sam_id, now_iso, now_iso),
            )

            msg = build_per_bill_digest(
                conn, bill_id="bill_elec_1", resident_id=sam_id, options=registry.options
            )
            assert "AUD 70.47" in msg["Subject"]
            body_text = msg.get_body(preferencelist=("plain",)).get_content()
            assert "Carried-Over Arrears Excluded: AUD 180.00" in body_text
            assert "SH-2026-04-ELEC" in body_text
            assert "house42@example.com" in body_text
            assert "12345" in body_text
            assert len(list(msg.iter_attachments())) == 1

            wmsg = build_weekly_digest(conn, resident_id=sam_id)
            assert "Weekly Household Digest" in wmsg["Subject"]

            sent_msgs: list[Any] = []

            async def _fake_send(m: Any) -> None:
                sent_msgs.append(m)

            count1 = await send_bill_approved_digests(
                conn, bill_id="bill_elec_1", options=registry.options, sender=_fake_send
            )
            count2 = await send_weekly_digests(conn, sender=_fake_send)
            assert count1 == 1
            assert count2 >= 2
            assert len(sent_msgs) == count1 + count2

            # Verify Osko tag alignment with reconciler.py
            from sharehouse.ops.digest_mailer import build_osko_memo_tag

            assert build_osko_memo_tag("2026-04-15", "streaming") == "SH-2026-04-STRM"
            assert build_osko_memo_tag("2026-04-15", "consumables") == "SH-2026-04-CONS"
            assert build_osko_memo_tag("2026-04-15", "other") == "SH-2026-04-OTHER"
