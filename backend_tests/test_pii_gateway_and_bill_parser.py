"""Tests for Stage 3A YAML templates, Fail-Closed PII Gateway, LLM adapters & Stage 4."""

from __future__ import annotations

import io
import json
from typing import Any

import httpx
import pikepdf
import pytest
from jsonschema import Draft202012Validator, FormatChecker
from reportlab.pdfgen import canvas

from sharehouse.config import detect_host_ram_mb
from sharehouse.db.engine import begin_immediate
from sharehouse.ingestion.llm_adapter import (
    extract_with_cloud_llm,
    extract_with_local_llm,
    load_strict_bill_schema,
)
from sharehouse.ingestion.pii_gateway import (
    PiiRedactionAbortError,
    build_redacted_wire_schema,
    load_household_pii_context,
    redact_bill_text,
    rehydrate_extracted_bill,
    scan_residual_leaks,
)
from sharehouse.ingestion.pipeline import IngestionService
from sharehouse.ingestion.validator import validate_and_score_bill
from sharehouse.ingestion.vendor_templates import (
    CompiledVendorTemplate,
    VendorTemplateRegistry,
    _assert_linear_time_regex,
)

ORIGIN_SAMPLE_TEXT = """
Origin Energy — Electricity Tax Invoice
Account Holder: May Power
Supply Address: 4/42 Maple St, Newtown NSW 2042
Account Number: 1002345678
Invoice Number: INV-2026-0001
Your Reference: DO-NOT-USE-THIS-AS-CRN
National Metering Identifier (NMI): 4102000123A
Issue Date: 15 Apr 2026
Due Date: 06 May 2026
Billing Period: 14 Jan 2026 to 13 Apr 2026
Read Type: Actual
Total Electricity Usage: 1,240.5 kWh
Previous Balance: $0.00
Payments Received: $0.00
New Charges: $429.00
Total GST included: $39.00
Total Amount Due: $429.00
Biller Code: 12345
Customer Reference Number: 9876 5432 10
No AutoPay scheduled
"""


def _make_origin_pdf(text: str, *, password: str | None = None) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    y = 770
    for line in text.strip().splitlines():
        c.drawString(40, y, line)
        y -= 15
    c.showPage()
    c.save()
    raw = buf.getvalue()
    if password is None:
        return raw
    enc_buf = io.BytesIO()
    with pikepdf.open(io.BytesIO(raw)) as pdf:
        pdf.save(
            enc_buf,
            encryption=pikepdf.Encryption(owner=password, user=password, R=6),
        )
    return enc_buf.getvalue()


def test_vendor_template_origin_and_credit_note_and_payment_method() -> None:
    reg = VendorTemplateRegistry.load_from_paths()
    extracted = reg.extract(ORIGIN_SAMPLE_TEXT.replace(" ", "\u00a0"))
    assert extracted is not None
    assert extracted["vendor_name"] == "Origin Energy"
    assert extracted["new_charges_cents"] == 42900
    assert extracted["tax_cents"] == 3900
    assert extracted["total_amount_due_cents"] == 42900
    assert extracted["payment_refs"]["bpay_biller_code"] == "12345"
    assert extracted["payment_refs"]["bpay_crn"] == "9876543210"
    assert extracted["payment_refs"]["bpay_crn_type"] == "fixed"
    assert extracted["utility_identifiers"]["nmi"] == "4102000123A"
    assert extracted["payment_method"] == "manual"
    assert extracted["usage"] == {"quantity": 1240.5, "unit": "kWh"}

    # Solar feed-in credit note (-$45.20 CR idempotent negation + nullable due_date)
    credit_text = """
    Origin Energy Tax Invoice
    Invoice Number: INV-2026-CR01
    National Metering Identifier (NMI): 4102000123A
    Issue Date: 15 Apr 2026
    No payment required — your account is in credit
    Billing Period: 14 Jan 2026 to 13 Apr 2026
    New Charges: $10.00
    Solar Feed-in Credit: -$55.20 CR
    Total GST: $0.91
    Total Amount Due: -$45.20 CR
    Biller Code: 12345
    """
    credit_ext = reg.extract(credit_text)
    assert credit_ext is not None
    assert credit_ext["due_date"] is None
    assert credit_ext["adjustments_credits_cents"] == -5520
    assert credit_ext["total_amount_due_cents"] == -4520
    assert credit_ext["is_credit_note"] is True

    # Negation lookbehind & positive PayTo/AutoPay/Direct Debit detection
    assert (
        reg.extract(ORIGIN_SAMPLE_TEXT.replace("No AutoPay scheduled", "AutoPay is scheduled"))[
            "payment_method"
        ]
        == "autopay"
    )  # type: ignore[index]
    assert (
        reg.extract(ORIGIN_SAMPLE_TEXT.replace("No AutoPay scheduled", "debited via PayTo"))[
            "payment_method"
        ]
        == "payto"
    )  # type: ignore[index]
    assert (
        reg.extract(
            ORIGIN_SAMPLE_TEXT.replace("No AutoPay scheduled", "Direct Debit is scheduled")
        )["payment_method"]
        == "direct_debit"
    )  # type: ignore[index]
    assert (
        reg.extract(ORIGIN_SAMPLE_TEXT.replace("No AutoPay scheduled", "not enrolled in AutoPay"))[
            "payment_method"
        ]
        == "manual"
    )  # type: ignore[index]

    # ReDoS AST hardening on custom templates (including line_items_table)
    for bad_pat in ("((a)+)+", "(a+){2,}", "(a|a)+", "(?<=a)b", r"(a)\1"):
        with pytest.raises(ValueError):
            _assert_linear_time_regex(bad_pat, "test_custom")

    with pytest.raises(ValueError):
        CompiledVendorTemplate.from_yaml_dict(
            {
                "template_id": "bad_line_items",
                "vendor_name": "Bad",
                "vendor_slug": "bad",
                "category": "other",
                "fields": {},
                "line_items_table": {
                    "enabled": True,
                    "header_patterns": {"description": "((desc)+)+"},
                    "charge_type_rules": [],
                },
            }
        )
    with pytest.raises(ValueError):
        CompiledVendorTemplate.from_yaml_dict(
            {
                "template_id": "bad_charge_rule",
                "vendor_name": "Bad",
                "vendor_slug": "bad",
                "category": "other",
                "fields": {},
                "line_items_table": {
                    "enabled": True,
                    "header_patterns": {"description": "desc"},
                    "charge_type_rules": [{"pattern": "(a|a)+", "charge_type": "other"}],
                },
            }
        )


def test_pii_gateway_stopword_address_wire_schema_and_rehydration(
    runtime_bundle: dict[str, Any],
) -> None:
    registry = runtime_bundle["registry"]
    now = "2026-04-01T00:00:00Z"

    with registry.db.raw_connection() as conn:
        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO house_settings (
                    house_id, house_name, property_address, house_bsb, house_account_number,
                    landlord_name, landlord_email, cloud_llm_enabled, created_at, updated_at
                ) VALUES (
                    'default', 'Maple House', 'Unit 4, 42 Maple Street, Newtown NSW 2042',
                    '062-000', '12345678', 'Arthur Landlord', 'landlord@example.com', 1, ?, ?
                );
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO residents (
                    id, house_id, display_name, full_name, aliases_json, email, phone, role, created_at, updated_at
                ) VALUES (
                    'res_may', 'default', 'May', 'May Power', '["M. Power", "Bill Green"]',
                    'may.power@example.com', '0412 345 678', 'member', ?, ?
                );
                """,
                (now, now),
            )

        raw_bill = (
            "Origin Energy Tax Invoice\n"
            "Account Holder: May Power\n"
            "Attention: Bill\nGreen\n"
            "Dear may,\n"
            "15 May 2026 — Peak Power Usage: 450 kWh\n"
            "Supply Address: 4/42 Maple St\n"
            "Email: may.power@example.com\n"
            "Phones: (02) 9123 4567 / +61 (0) 412 345 678 / 0412.345.678\n"
            "BSB: 062 000 / BSB - 083123 / BSB: 083.123\n"
            "Account Number: 1234 5678\n"
            "Biller Code: 12345\n"
            "BPAY Ref: 9876543210\n"
            "NMI: 4102000123A\n"
            "IBAN: de89-3704-0044-0532-0130-00\n"
        )

        ctx = load_household_pii_context(conn)
        session = redact_bill_text(raw_bill, ctx)
        nonce = session.nonce
        assert len(nonce) == 6

        # Stopword guard: "15 May 2026" and "Peak Power Usage" are NOT corrupted!
        assert "15 May 2026" in session.redacted_text
        assert "Peak Power Usage" in session.redacted_text
        # Account Holder, lowercase "Dear may,", multiline "Bill\nGreen", street-only address ARE redacted!
        assert "May Power" not in session.redacted_text
        assert "Dear may," not in session.redacted_text
        assert "Bill\nGreen" not in session.redacted_text
        assert "4/42 Maple St" not in session.redacted_text
        assert f"[HOUSE_ADDRESS_{nonce}]" in session.redacted_text
        assert "may.power@example.com" not in session.redacted_text
        assert "9123 4567" not in session.redacted_text
        assert "345 678" not in session.redacted_text
        assert "0412.345.678" not in session.redacted_text
        assert "062 000" not in session.redacted_text
        assert "083123" not in session.redacted_text
        assert "083.123" not in session.redacted_text
        assert "1234 5678" not in session.redacted_text
        assert "9876543210" not in session.redacted_text
        assert "12345" in session.redacted_text  # BPAY Biller Code stays unmasked
        assert "4102000123A" not in session.redacted_text
        assert "de89-3704" not in session.redacted_text

        # Residual scan passes cleanly
        assert scan_residual_leaks(session.redacted_text, ctx) is None

        # Real scan_residual_leaks catches every PII category when unredacted
        assert scan_residual_leaks("Street: 4/42 Maple St", ctx) == "household_address"
        assert scan_residual_leaks("Dear may, hello", ctx) == "resident_name_contextual"
        assert scan_residual_leaks("Contact Bill\nGreen", ctx) == "resident_name"
        assert scan_residual_leaks("Call (02) 9123 4567", ctx) == "au_phone"
        assert scan_residual_leaks("BSB - 083123", ctx) == "bsb_pattern"
        assert scan_residual_leaks("Account No: 99887766", ctx) == "account_number_context"
        assert scan_residual_leaks("BPAY Ref: 9876543210", ctx) == "bpay_crn"
        assert scan_residual_leaks("NMI: 4102000123A", ctx) == "nmi"
        assert scan_residual_leaks("MIRN: 5500112233", ctx) == "mirn_dpi"
        assert scan_residual_leaks("IBAN de89-3704-0044-0532-0130-00", ctx) == "mod97_iban"

        # Redacted-Wire JSON Schema validates nonce tokens while preserving strict constraints
        strict_schema = load_strict_bill_schema()
        wire_schema = build_redacted_wire_schema(strict_schema, nonce)
        validator = Draft202012Validator(wire_schema, format_checker=FormatChecker())

        wire_payload = {
            "schema_version": "1.0.0",
            "vendor_name": "Origin Energy",
            "category": "electricity",
            "currency": "AUD",
            "issue_date": "2026-05-15",
            "due_date": "2026-06-05",
            "period_start": "2026-02-15",
            "period_end": "2026-05-14",
            "new_charges_cents": 22000,
            "previous_balance_cents": 0,
            "payments_received_cents": 0,
            "adjustments_credits_cents": 0,
            "tax_cents": 2000,
            "total_amount_due_cents": 22000,
            "meter_read_type": "actual",
            "payment_method": "manual",
            "extraction_tier": "cloud_llm",
            "confidence_score": 0.95,
            "validation_status": "PASS",
            "payment_refs": {
                "bpay_biller_code": "12345",
                "bpay_crn": f"[BPAY_CRN_1_{nonce}]",
                "bpay_crn_type": "fixed",
                "bsb": f"[BSB_1_{nonce}]",
                "account_number": f"[ACCT_1_{nonce}]",
                "iban": f"[IBAN_1_{nonce}]",
            },
            "utility_identifiers": {
                "nmi": f"[NMI_1_{nonce}]",
                "account_ref": f"[ACCT_1_{nonce}]",
            },
            "notes": f"Echoed resident [RESIDENT_1_{nonce}] must NEVER rehydrate",
        }
        assert list(validator.iter_errors(wire_payload)) == []

        rehydrated = rehydrate_extracted_bill(wire_payload, session.token_map)
        assert rehydrated["payment_refs"]["bpay_crn"] == "9876543210"
        assert rehydrated["payment_refs"]["bsb"] == "062-000"
        assert rehydrated["payment_refs"]["account_number"] == "12345678"
        assert rehydrated["payment_refs"]["iban"] == "DE89370400440532013000"
        assert rehydrated["utility_identifiers"]["nmi"] == "4102000123A"
        assert rehydrated["utility_identifiers"]["account_ref"] == "12345678"
        # Strict allowlist: non-allowlisted notes MUST NOT expand tokens!
        assert "May Power" not in str(rehydrated["notes"])

        # Token-type prefix allowlist: disallowed prefixes MUST NOT rehydrate even in allowlisted fields!
        disallowed_wire = {
            "payment_refs": {
                "payid_value": f"[EMAIL_1_{nonce}]",
                "bpay_crn": f"[CARD_1_{nonce}]",
            },
            "utility_identifiers": {
                "account_ref": f"[RESIDENT_1_{nonce}]",
            },
        }
        aug_map = dict(session.token_map)
        aug_map[f"[CARD_1_{nonce}]"] = "4111111111111111"
        disallowed_rehydrated = rehydrate_extracted_bill(disallowed_wire, aug_map)
        assert disallowed_rehydrated["payment_refs"]["payid_value"] == f"[EMAIL_1_{nonce}]"
        assert disallowed_rehydrated["payment_refs"]["bpay_crn"] == f"[CARD_1_{nonce}]"
        assert (
            disallowed_rehydrated["utility_identifiers"]["account_ref"] == f"[RESIDENT_1_{nonce}]"
        )


async def test_pii_gateway_fail_closed_leak_abort_and_llm_adapters(
    runtime_bundle: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = runtime_bundle["registry"]
    now = "2026-04-01T00:00:00Z"
    with registry.db.raw_connection() as conn:
        with begin_immediate(conn):
            conn.execute(
                "INSERT INTO house_settings (house_id, house_name, cloud_llm_enabled, created_at, updated_at) VALUES ('default', 'House', 1, ?, ?);",
                (now, now),
            )
            conn.execute(
                "INSERT INTO residents (id, house_id, display_name, full_name, email, role, created_at, updated_at) VALUES ('res_1', 'default', 'Alice', 'Alice Wonderland', 'alice@house.com', 'admin', ?, ?);",
                (now, now),
            )

        # Test REAL scan_residual_leaks catching an unredacted leak before any TLS call
        from sharehouse.ingestion.pii_gateway import RedactionSession

        monkeypatch.setattr(
            "sharehouse.ingestion.pii_gateway.redact_bill_text",
            lambda txt, _ctx: RedactionSession(nonce="abcdef", redacted_text=txt, token_map={}),
        )

        tls_called = False

        def _abort_transport(_req: httpx.Request) -> httpx.Response:
            nonlocal tls_called
            tls_called = True
            return httpx.Response(200, json={})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_abort_transport)) as client:
            with pytest.raises(PiiRedactionAbortError) as exc_info:
                await extract_with_cloud_llm(
                    "Invoice for Alice Wonderland",
                    conn=conn,
                    provider="openai",
                    model="gpt-4o-mini",
                    api_key="sk-test",
                    audit=registry.audit,
                    bill_id="bill_abort_1",
                    http_client=client,
                )
            assert exc_info.value.matched_rule_type == "resident_name"
            assert tls_called is False  # Zero TLS connection opened!

        audit_row = conn.execute(
            "SELECT action, diff_json FROM audit_events WHERE action='PII_REDACTION_ABORT';"
        ).fetchone()
        assert audit_row is not None
        assert "Alice" not in str(audit_row["diff_json"])
        assert "resident_name" in str(audit_row["diff_json"])

    # Local Ollama retry-once on validation failure (123.0 float -> 12300 int)
    ollama_calls = 0

    def _ollama_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal ollama_calls
        ollama_calls += 1
        payload = {
            "schema_version": "1.0.0",
            "vendor_name": "Aussie Broadband",
            "category": "internet",
            "currency": "AUD",
            "issue_date": "2026-04-01",
            "due_date": "2026-04-15",
            "period_start": "2026-04-01",
            "period_end": "2026-04-30",
            "new_charges_cents": 123.0 if ollama_calls == 1 else 12300,
            "previous_balance_cents": 0,
            "payments_received_cents": 0,
            "adjustments_credits_cents": 0,
            "tax_cents": 1118,
            "total_amount_due_cents": 12300,
            "meter_read_type": "not_applicable",
            "payment_method": "autopay",
            "extraction_tier": "local_llm",
            "confidence_score": 0.92,
            "validation_status": "PASS",
            "payment_refs": {},
        }
        return httpx.Response(200, json={"message": {"content": json.dumps(payload)}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_ollama_handler)) as client:
        local_res = await extract_with_local_llm(
            "Aussie Broadband $123.00",
            endpoint_url="http://ollama.lan:11434",
            http_client=client,
        )
        assert ollama_calls == 2
        assert local_res is not None
        assert local_res["new_charges_cents"] == 12300


def test_stage4_validation_gst_arrears_amendments_and_auto_approve(
    runtime_bundle: dict[str, Any],
) -> None:
    registry = runtime_bundle["registry"]
    now = "2026-04-01T00:00:00Z"

    with registry.db.raw_connection() as conn:
        with begin_immediate(conn):
            conn.execute(
                "INSERT INTO house_settings (house_id, house_name, created_at, updated_at) VALUES ('default', 'House', ?, ?);",
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO vendor_profiles (
                    id, house_id, vendor_slug, vendor_name, category, gst_mode,
                    auto_approve_enabled, prior_approved_bills_count, created_at, updated_at
                ) VALUES ('ven_elec', 'default', 'origin_au', 'Origin Energy', 'electricity', 'gst_inclusive_10pct', 1, 2, ?, ?);
                """,
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO vendor_profiles (
                    id, house_id, vendor_slug, vendor_name, category, gst_mode,
                    auto_approve_enabled, prior_approved_bills_count, created_at, updated_at
                ) VALUES ('ven_water', 'default', 'sydney_water', 'Sydney Water', 'water', 'gst_free_0pct', 0, 0, ?, ?);
                """,
                (now, now),
            )

        ven_elec = conn.execute("SELECT * FROM vendor_profiles WHERE id='ven_elec';").fetchone()
        ven_water = conn.execute("SELECT * FROM vendor_profiles WHERE id='ven_water';").fetchone()

        # 1. Clean bill eligible for opted-in auto-approve
        clean_bill = {
            "schema_version": "1.0.0",
            "vendor_name": "Origin Energy",
            "category": "electricity",
            "currency": "AUD",
            "issue_date": "2026-04-15",
            "due_date": "2026-05-06",
            "period_start": "2026-01-14",
            "period_end": "2026-04-13",
            "new_charges_cents": 42900,
            "previous_balance_cents": 0,
            "payments_received_cents": 0,
            "adjustments_credits_cents": 0,
            "tax_cents": 3900,
            "total_amount_due_cents": 42900,
            "meter_read_type": "actual",
            "payment_method": "manual",
            "extraction_tier": "template",
            "confidence_score": 1.0,
            "validation_status": "PASS",
            "payment_refs": {
                "bpay_biller_code": "12345",
                "bpay_crn": "9876543210",
                "bpay_crn_type": "fixed",
            },
            "utility_identifiers": {"nmi": "4102000123A", "invoice_number": "INV-1001"},
            "usage": {"quantity": 1240.5, "unit": "kWh"},
        }
        r_clean = validate_and_score_bill(conn, clean_bill, vendor_row=ven_elec)
        assert r_clean.validation_status == "PASS"
        assert r_clean.auto_approved is True
        assert r_clean.bill_status == "APPROVED"

        # 2. GST-free AU water bill (tax_cents = 0 is valid PASS)
        water_bill = dict(clean_bill)
        water_bill["vendor_name"] = "Sydney Water"
        water_bill["category"] = "water"
        water_bill["new_charges_cents"] = 19460
        water_bill["tax_cents"] = 0
        water_bill["total_amount_due_cents"] = 19460
        water_bill["utility_identifiers"] = {"invoice_number": "SW-1001"}
        r_water = validate_and_score_bill(conn, water_bill, vendor_row=ven_water)
        assert r_water.validation_status == "PASS"
        assert r_water.auto_approved is False  # auto_approve_enabled = 0

        # 3. Arrears isolation + blocked auto-approve
        arrears_bill = dict(clean_bill)
        arrears_bill["previous_balance_cents"] = 18000
        arrears_bill["new_charges_cents"] = 24000
        arrears_bill["tax_cents"] = 2182
        arrears_bill["total_amount_due_cents"] = 42000
        arrears_bill["utility_identifiers"] = {"nmi": "4102000123A", "invoice_number": "INV-1002"}
        r_arr = validate_and_score_bill(conn, arrears_bill, vendor_row=ven_elec)
        assert r_arr.validation_status == "WARN"
        assert r_arr.auto_approved is False
        assert r_arr.splittable_principal_cents == 24000
        assert r_arr.overdue_carryover_cents == 18000
        assert any(a["code"] == "ARREARS_CARRIED_OVER" for a in r_arr.anomalies)
        assert r_arr.arrears_alert_payload is not None

        # 4. Overdue reminder exclusion vs Amended bill linking
        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO bills (
                    id, house_id, vendor_id, vendor_name, category, currency,
                    issue_date, period_start, period_end,
                    new_charges_cents, previous_balance_cents, payments_received_cents,
                    adjustments_credits_cents, tax_cents, total_amount_due_cents,
                    extraction_tier, confidence_score, validation_status, status,
                    invoice_number, created_at, updated_at
                ) VALUES (
                    'bill_prior', 'default', 'ven_elec', 'Origin Energy', 'electricity', 'AUD',
                    '2026-04-15', '2026-01-14', '2026-04-13',
                    30000, 0, 0, 0, 2727, 30000, 'template', 1.0, 'PASS', 'APPROVED',
                    'INV-5000', ?, ?
                );
                """,
                (now, now),
            )

        overdue_notice = dict(clean_bill)
        overdue_notice["previous_balance_cents"] = 30000
        overdue_notice["new_charges_cents"] = 0
        overdue_notice["adjustments_credits_cents"] = 1500
        overdue_notice["tax_cents"] = 0
        overdue_notice["total_amount_due_cents"] = 31500
        overdue_notice["utility_identifiers"] = {
            "nmi": "4102000123A",
            "invoice_number": "INV-5000-LATE",
        }
        r_late = validate_and_score_bill(conn, overdue_notice, vendor_row=ven_elec)
        assert r_late.supersedes_bill_id is None
        assert not any(a["code"] == "AMENDED_BILL_DETECTED" for a in r_late.anomalies)

        amended = dict(clean_bill)
        amended["new_charges_cents"] = 26500
        amended["tax_cents"] = 2409
        amended["total_amount_due_cents"] = 26500
        amended["utility_identifiers"] = {"nmi": "4102000123A", "invoice_number": "INV-5000-R"}
        r_amend = validate_and_score_bill(conn, amended, vendor_row=ven_elec)
        assert r_amend.supersedes_bill_id == "bill_prior"
        assert any(a["code"] == "AMENDED_BILL_DETECTED" for a in r_amend.anomalies)
        assert r_amend.auto_approved is False


async def test_full_ingestion_service_upload_and_unlock(runtime_bundle: dict[str, Any]) -> None:
    registry = runtime_bundle["registry"]
    svc = registry.ingestion
    assert isinstance(svc, IngestionService)

    emitted: list[tuple[str, dict[str, Any]]] = []

    class _FakeBus:
        async def emit_ha_event(self, event_type: str, payload: dict[str, Any]) -> None:
            emitted.append((event_type, payload))

        async def publish_mqtt_state(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def enqueue_actionable_notification(self, *args: Any, **kwargs: Any) -> None:
            pass

    registry.event_bus = _FakeBus()
    now = "2026-04-01T00:00:00Z"

    with registry.db.raw_connection() as conn:
        with begin_immediate(conn):
            conn.execute(
                "INSERT INTO house_settings (house_id, house_name, created_at, updated_at) VALUES ('default', 'House', ?, ?);",
                (now, now),
            )
            conn.execute(
                "INSERT INTO residents (id, house_id, display_name, full_name, role, created_at, updated_at) VALUES ('res_admin', 'default', 'Alice', 'Alice Admin', 'admin', ?, ?);",
                (now, now),
            )

        # Encrypted PDF -> creates password-required HITL draft -> then unlocked via unlock_bill_pdf
        enc_pdf = _make_origin_pdf(ORIGIN_SAMPLE_TEXT, password="secretpw")
        res1 = await svc.ingest_uploaded_bill(
            conn,
            enc_pdf,
            "origin_locked.pdf",
            "application/pdf",
            "res_admin",
            category="electricity",
            notes="Uploaded via test",
        )
        assert res1["pdf_password_required"] is True
        assert res1["status"] == "NEEDS_REVIEW"
        assert res1["duplicate"] is False
        bill_id = res1["id"]

        # Duplicate upload returns same bill with both "duplicate" and "_duplicate"
        dup_res = await svc.ingest_uploaded_bill(
            conn, enc_pdf, "origin_locked.pdf", "application/pdf", "res_admin"
        )
        assert dup_res["duplicate"] is True
        assert dup_res["_duplicate"] is True
        assert dup_res["id"] == bill_id

        # Unlock with password and save to vault
        unlocked = await svc.unlock_bill_pdf(conn, bill_id, "secretpw", True, "res_admin")
        assert unlocked["pdf_password_required"] is False
        assert unlocked["extracted"]["new_charges_cents"] == 42900
        assert any(ev[0] == "sharehouse_bill_received" for ev in emitted)

        # Auto-approved bill atomically posts ledger splits + journal_entry (never orphaned APPROVED)
        with begin_immediate(conn):
            conn.execute(
                "INSERT INTO rooms (id, house_id, name, weight_milli, created_at, updated_at) VALUES ('room_1', 'default', 'Room 1', 1000, ?, ?);",
                (now, now),
            )
            conn.execute(
                "INSERT INTO occupancies (id, house_id, resident_id, room_id, move_in_date, created_at, updated_at) VALUES ('occ_1', 'default', 'res_admin', 'room_1', '2026-01-01', ?, ?);",
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO vendor_profiles (
                    id, house_id, vendor_slug, vendor_name, category,
                    auto_approve_enabled, prior_approved_bills_count, created_at, updated_at
                ) VALUES ('ven_auto', 'default', 'origin_energy_au', 'Origin Energy', 'electricity', 1, 1, ?, ?);
                """,
                (now, now),
            )

        auto_pdf = _make_origin_pdf(ORIGIN_SAMPLE_TEXT.replace("INV-2026-0001", "INV-2026-AUTO1"))
        auto_res = await svc.ingest_uploaded_bill(
            conn, auto_pdf, "origin_auto.pdf", "application/pdf", "res_admin"
        )
        assert auto_res["status"] == "APPROVED"
        auto_id = auto_res["id"]
        splits_cnt = conn.execute(
            "SELECT COUNT(*) AS cnt FROM bill_splits WHERE bill_id = ?;", (auto_id,)
        ).fetchone()["cnt"]
        je_cnt = conn.execute(
            "SELECT COUNT(*) AS cnt FROM journal_entries WHERE bill_id = ? AND is_posted = 1;",
            (auto_id,),
        ).fetchone()["cnt"]
        assert int(splits_cnt) >= 1
        assert int(je_cnt) == 1

        # Verify scheduler callbacks registered in registry.extra
        assert callable(registry.extra.get("email_poll_callback"))
        assert callable(registry.extra.get("attachment_purge_callback"))

        # Ingest raw email with Origin Energy PDF attachment
        from email.message import EmailMessage

        eml = EmailMessage()
        eml["From"] = "Origin Energy <billing@originenergy.com.au>"
        eml["To"] = "42maple.bills+elec@gmail.com"
        eml["Subject"] = "Origin Energy Tax Invoice"
        eml["Message-ID"] = "<origin-raw-1@originenergy.com.au>"
        eml.set_content("Your electricity bill is attached.")
        eml.add_attachment(
            _make_origin_pdf(ORIGIN_SAMPLE_TEXT.replace("INV-2026-0001", "INV-2026-0002")),
            maintype="application",
            subtype="pdf",
            filename="origin_bill_2.pdf",
        )
        eml_res = await svc.ingest_raw_email(conn, None, "INBOX", 1, 10, eml.as_bytes())
        assert eml_res["triage_class"] == "UTILITY_BILL"
        assert eml_res["bill_created"] is True

    assert detect_host_ram_mb() > 0
