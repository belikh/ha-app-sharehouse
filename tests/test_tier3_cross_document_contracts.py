"""Tier 3: Cross-document contract alignment, Markdown link integrity & verified citations.

Opaque-box tests enforcing Interface Contracts #1-#6 from PROJECT.md across
README.md, docs/01-*..docs/09-*, and specs/*.
"""

from __future__ import annotations

import re
import sqlite3
import urllib.parse
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.tier3


def _read(path: Path) -> str:
    assert path.exists(), f"Required file missing: {path}"
    return path.read_text(encoding="utf-8")


def _is_placeholder_host(hostname: str, placeholder_hosts: frozenset[str]) -> bool:
    host = hostname.lower().rstrip(".")
    return any(host == ph or host.endswith(f".{ph}") for ph in placeholder_hosts)


def _extract_https_urls(text: str) -> list[str]:
    raw_urls = re.findall(r"https://[^\s\)\]\>\"'`]+", text)
    cleaned: list[str] = []
    for u in raw_urls:
        # Strip trailing sentence punctuation cleanly
        u_clean = u.rstrip(".,;:!?")
        cleaned.append(u_clean)
    return cleaned


def _extract_references_sections(text: str) -> str:
    """Extract text inside ## Sources / ## References / ### Sources / ### References sections."""
    lines = text.splitlines()
    captured: list[str] = []
    in_section = False
    section_level = 0
    heading_re = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
    ref_title_re = re.compile(r"\b(sources|references|citations|bibliography)\b", re.IGNORECASE)

    for line in lines:
        m = heading_re.match(line)
        if m:
            level = len(m.group(1))
            title = m.group(2)
            if in_section and level <= section_level:
                in_section = False
            if not in_section and ref_title_re.search(title):
                in_section = True
                section_level = level
                continue
        if in_section:
            captured.append(line)
    return "\n".join(captured)


# ---------------------------------------------------------------------------
# 3.1 — Markdown Relative Link Integrity & Master Index Coverage
# ---------------------------------------------------------------------------


def test_markdown_relative_links_resolve(
    workspace_root: Path, all_markdown_paths: list[Path], e2e: Any
) -> None:
    root_resolved = workspace_root.resolve()
    failures: list[str] = []

    for doc_path in all_markdown_paths:
        assert doc_path.exists(), f"Missing Markdown deliverable: {doc_path}"
        links = e2e.extract_relative_markdown_links(doc_path)
        for line_no, raw_target, clean in links:
            if clean.lower().startswith("file:") or clean.startswith("/"):
                failures.append(
                    f"{doc_path.relative_to(root_resolved)}:{line_no} -> {raw_target!r} "
                    f"(Absolute/file:// filesystem link not portable)"
                )
                continue
            resolved = (doc_path.parent / clean).resolve()
            if not resolved.is_relative_to(root_resolved):
                failures.append(
                    f"{doc_path.relative_to(root_resolved)}:{line_no} -> {raw_target!r} "
                    f"(Escapes workspace root: {resolved})"
                )
                continue
            if not resolved.exists():
                failures.append(
                    f"{doc_path.relative_to(root_resolved)}:{line_no} -> {raw_target!r} "
                    f"(Target does not exist: {resolved})"
                )

    assert not failures, "Broken relative Markdown links detected:\n" + "\n".join(failures)


def test_readme_references_all_docs_and_specs(
    readme_path: Path, e2e: Any
) -> None:
    readme_text = _read(readme_path)
    missing: list[str] = []
    for rel in (*e2e.REQUIRED_DOCS, *e2e.REQUIRED_SPECS):
        filename = Path(rel).name
        if rel not in readme_text and filename not in readme_text:
            missing.append(rel)
    assert not missing, f"README.md fails to index required deliverables: {missing}"


# ---------------------------------------------------------------------------
# 3.2 — Contract #1: HA App & Network Identity Cross-Document Alignment
# ---------------------------------------------------------------------------


def test_contract1_ha_app_and_network_identity(
    workspace_root: Path,
    docs_dir: Path,
    specs_dir: Path,
    all_markdown_paths: list[Path],
    config_yaml: dict[str, Any],
    repository_yaml: dict[str, Any],
    openapi_spec: dict[str, Any],
    apparmor_text: str,
    schema_sql_text: str,
    e2e: Any,
) -> None:
    # Manifest checks
    assert config_yaml.get("slug") == "sharehouse"
    assert set(config_yaml.get("arch") or []) == set(e2e.REQUIRED_ARCHS)
    assert config_yaml.get("init") is False
    assert config_yaml.get("ingress") is True
    assert config_yaml.get("ingress_port") == 8099
    assert config_yaml.get("ingress_stream") is True
    assert config_yaml.get("panel_admin") is False
    assert config_yaml.get("host_network", False) is False
    assert config_yaml.get("hassio_role") not in {"manager", "admin"}
    assert (config_yaml.get("ports") or {}).get("8098/tcp", "MISSING") is None
    assert config_yaml.get("backup") == "cold"
    assert int(config_yaml.get("timeout", -1)) == 30
    assert "8099" in str(config_yaml.get("watchdog", "")) and "/api/health" in str(
        config_yaml.get("watchdog", "")
    )
    assert "mqtt:want" in (config_yaml.get("services") or [])
    mounts = e2e.normalize_ha_map(config_yaml.get("map") or [])
    assert "share" in mounts and mounts["share"] is False
    assert not (specs_dir / "build.yaml").exists() and not (workspace_root / "build.yaml").exists()
    assert "codenotary" not in config_yaml and "codenotary" not in repository_yaml

    doc3 = _read(docs_dir / "03-ha-addon-platform-architecture.md")
    doc4 = _read(docs_dir / "04-security-privacy-and-auth.md")
    doc5 = _read(docs_dir / "05-email-ingestion-and-bill-parsing.md")
    doc7 = _read(docs_dir / "07-australian-banking-and-reconciliation.md")
    doc8 = _read(docs_dir / "08-data-model-and-api-contracts.md")
    openapi_text = _read(specs_dir / "openapi.yaml")

    # Ports 8099 & 8098 across docs/03, 04, 08
    for label, text in (("docs/03", doc3), ("docs/04", doc4), ("docs/08", doc8)):
        assert "8099" in text and "8098" in text, f"{label} must reference both ports 8099 and 8098"

    # Trusted IP 172.30.32.2 and header X-Remote-User-Id
    for label, text in (
        ("docs/03", doc3),
        ("docs/04", doc4),
        ("docs/08", doc8),
        ("specs/openapi.yaml", openapi_text),
    ):
        assert "X-Remote-User-Id" in text, f"{label} must reference X-Remote-User-Id"
    for label, text in (("docs/03", doc3), ("docs/04", doc4), ("docs/08", doc8)):
        assert "172.30.32.2" in text, f"{label} must reference trusted Ingress IP 172.30.32.2"

    # panel_admin: false in docs/03 and docs/04
    panel_admin_re = re.compile(r"panel_admin[^\n]{0,80}false", re.IGNORECASE)
    for label, text in (("docs/03", doc3), ("docs/04", doc4)):
        assert panel_admin_re.search(text), f"{label} must specify panel_admin: false"

    # Explicit v1.0 backup: cold mode in docs/03 (quote/backtick-tolerant, rejecting negated mentions)
    backup_cold_re = re.compile(
        r"""(?:`?backup`?\s*[:=]\s*`?['"]?cold['"]?`?|"""
        r"""(?:^|[\s(`'"])`?['"]?cold['"]?`?[- ]+`?backup`?\b|"""
        r"""`?backup`?[^\n]{0,40}`?['"]?cold['"]?`?)""",
        re.IGNORECASE,
    )
    negate_cold_re = re.compile(
        r"""\b(?:instead\s+of|rather\s+than|not|never|avoid\w*|replac(?:e|es|ed|ing)|reject\w*|no\s+longer|disabl\w*|deprecat\w*)\s+"""
        r"""(?:(?:a|the)\s+)?(?:(?:use|uses|using|set|setting|enable|enabling|run|running)\s+)?"""
        r"""[`*\"']*(?:backup\s*[:=]\s*['"]?)?cold\b"""
        r"""|[`*\"']*\b(?:backup\s*[:=]\s*['"]?cold['"]?[`*\"']*|cold['"]?[`*\"']*[- ]+backup[`*\"']*)\s+"""
        r"""(?:is|are|was)\s+(?:not|never|disabled|replaced|deprecated|avoided|rejected)\b""",
        re.IGNORECASE,
    )
    valid_cold_clauses = [
        clause
        for ln in doc3.splitlines()
        for clause in re.split(r"(?:[.;]\s+|\|)", ln)
        if backup_cold_re.search(clause) and not negate_cold_re.search(clause)
    ]
    assert valid_cold_clauses, (
        "docs/03 must explicitly document v1.0 backup: cold mode (non-negated) matching specs/config.yaml"
    )

    # Cross-document X-Remote-User-Name prohibition check (prose only; fenced HTTP examples ignored)
    endorse_uname_re = re.compile(
        r"""\b(?:key(?:ed|ing)?|authenticate\w*|authorize\w*|authoris\w*|identify\w*|primary\s+key|rbac|map(?:ped|ping)?|trust(?:ed|ing)?|bind(?:ing)?)\b"""
        r"""((?:(?!\.\s)[^\n;!?|]){0,60}?)\b(?:on|by|using|via|with|as|to)\s+[`*\"']*X-Remote-User-Name\b"""
        r"""|\bX-Remote-User-Name\b[`*\"']*\s+(?:as\s+(?:the\s+)?(?:primary\s+key|unique\s+key|auth\w*|identity|identifier)|for\s+(?:auth\w*|rbac|identity|keying))""",
        re.IGNORECASE,
    )
    uname_pre_neg_re = re.compile(
        r"\b(?:not|never|don't|do\s+not|cannot|can't|must\s+not|should\s+not|"
        r"avoid\w*|forbid\w*|prohibit\w*|ban(?:ned|s|ning)?|reject\w*|disallow\w*|"
        r"anti[- ]pattern|risk\w*|danger\w*|warning|instead\s+of|rather\s+than|ignored?|"
        r"spoof\w*|threat\w*|attack\w*|hijack\w*|vulnerab\w*)\b",
        re.IGNORECASE,
    )
    uname_subord_split_re = re.compile(
        r"(?:[.!?](?:\s+|$)|\b(?:while|whereas|because|since|although|though)\b)",
        re.IGNORECASE,
    )
    uname_copula_split_re = re.compile(r"(?:[,.;!?|]|\b(?:and|but)\b)", re.IGNORECASE)
    uname_post_conseq_re = re.compile(
        r"^(?:[`*\"')]*(?:\s*\([^)]{0,35}\))?(?:\s+(?:for|as|in)\s+[^,.;!?|]{1,25})?)?"
        r"\s*(?:breaks?|fails?\b(?!\s+closed)|"
        r"enables?\s+(?:spoofing|hijack\w*|takeover)|allows?\s+(?:spoofing|hijack\w*|takeover)|"
        r"introduces?\s+[^\n.;]{0,30}(?:vulnerab\w*|spoof\w*|risk\w*)|"
        r"must\s+(?:not|never)\s+be)\b",
        re.IGNORECASE,
    )
    uname_post_copula_re = re.compile(
        r"^(?:[`*\"')]*(?:\s*\([^)]{0,35}\))?[^,.;!?|]{0,45})?"
        r"\b(?:is|are|was|would\s+be|remains)\s+"
        r"(?:(?:strictly|explicitly|therefore|thus|consequently)\s+)*"
        r"(?:unsafe|insecure|banned|forbidden|prohibited|disallowed|rejected|invalid|"
        r"vulnerable|dangerous|broken|an?\s+anti[- ]pattern|not\s+(?:safe|allowed|permitted|supported))\b",
        re.IGNORECASE,
    )
    uname_post_anaphora_table_re = re.compile(
        r",\s*which\s+(?:breaks?|fails?\b(?!\s+closed)|enables?\s+(?:spoofing|hijack\w*|takeover)|"
        r"allows?\s+(?:spoofing|hijack\w*|takeover)|"
        r"is\s+[^\n.;]{0,30}(?:unsafe|insecure|banned|forbidden|prohibited|vulnerable|broken))\b"
        r"|;\s*therefore\s+it\s+is\s+(?:(?:strictly|explicitly)\s+)?(?:unsafe|insecure|banned|forbidden|prohibited|rejected)\b"
        r"|\band\s+is\s+(?:therefore\s+)?(?:(?:strictly|explicitly)\s+)?(?:unsafe|insecure|banned|forbidden|prohibited|rejected)\b"
        r"|\|\s*(?:[^\w|\s]{1,6}\s*){0,2}(?:\*\*)?(?:mitigated\s+by|excluded|banned|prohibited|rejected|disqualified|not\s+supported|hard\s+no|anti[- ]pattern|unsafe|no)\b",
        re.IGNORECASE,
    )
    prohibit_uname_re = re.compile(
        r"\b(never|do\s+not|don't|must\s+not|cannot|can't|forbid\w*|prohibit\w*|avoid\w*|reject\w*|"
        r"ban(?:ned|s|ning)?|disallow\w*|unsafe|insecure|mutable|spoof\w*|untrusted|mitigat\w*|"
        r"not\s+supported|hard\s+no|anti[- ]pattern|excluded|disqualified|"
        r"non[- ]authoritative|not\s+authoritative|not\s+used|not\s+key\w*|danger\w*|renam\w*|"
        r"display[- ]+only|display\s*/\s*audit|audit[- ]+logging[- ]+only|logging[- ]+only|"
        r"ignored?\s+for\s+auth\w*|informational[- ]+only|ui[- ]+display[- ]+only|cosmetic[- ]+only)\b|"
        r"\b(?:instead\s+of|rather\s+than)\s+(?:the\s+)?(?:mutable\s+)?[`*\"']*X-Remote-User-Name\b",
        re.IGNORECASE,
    )
    block_start_re = re.compile(r"^\s*(?:[-*+]|\d+[.)]|#|\|)")

    doc4_uname_hits = 0
    uname_violations: list[str] = []
    for md_path in all_markdown_paths:
        md_prose_lines = e2e.strip_fenced_code_blocks(_read(md_path)).splitlines()
        is_doc4 = md_path.name == "04-security-privacy-and-auth.md"
        for idx, ln in enumerate(md_prose_lines):
            if "X-Remote-User-Name" not in ln:
                continue
            if is_doc4:
                doc4_uname_hits += 1

            # Check clause-local positive endorsement (never allowed even if an adjacent line has 'never')
            endorsed = False
            for m in endorse_uname_re.finditer(ln):
                clause_prefix = re.split(r"[.;!?]\s+", ln[: m.start()])[-1]
                prefix_words = re.findall(r"[A-Za-z0-9'-]+", clause_prefix)[-6:]
                between_text = m.group(1) or ""
                after_text = ln[m.end() :]
                same_sentence_suffix = uname_subord_split_re.split(after_text, maxsplit=1)[0]
                same_clause_suffix = same_sentence_suffix.split(";", 1)[0]
                copula_clause = uname_copula_split_re.split(same_clause_suffix, maxsplit=1)[0]
                if (
                    not uname_pre_neg_re.search(" ".join(prefix_words))
                    and not uname_pre_neg_re.search(between_text)
                    and not uname_post_conseq_re.search(copula_clause)
                    and not uname_post_copula_re.search(copula_clause)
                    and not uname_post_anaphora_table_re.search(same_sentence_suffix)
                ):
                    uname_violations.append(
                        f"{md_path.name}:{idx + 1} [endorses X-Remote-User-Name for auth/keying]: {ln.strip()[:140]}"
                    )
                    endorsed = True
                    break
            if not endorsed:
                # Build tight context window: hit line + +-1 continuation line (no blank line or separate list/table item)
                win_lines = [ln]
                if (
                    idx > 0
                    and md_prose_lines[idx - 1].strip()
                    and not block_start_re.match(ln)
                    and not md_prose_lines[idx - 1].lstrip().startswith(("#", "|"))
                ):
                    win_lines.insert(0, md_prose_lines[idx - 1])
                if (
                    idx + 1 < len(md_prose_lines)
                    and md_prose_lines[idx + 1].strip()
                    and not block_start_re.match(md_prose_lines[idx + 1])
                ):
                    win_lines.append(md_prose_lines[idx + 1])
                if not prohibit_uname_re.search("\n".join(win_lines)):
                    uname_violations.append(
                        f"{md_path.name}:{idx + 1} [missing prohibition/display-only warning]: {ln.strip()[:140]}"
                    )

    assert doc4_uname_hits >= 1, (
        "docs/04 must explicitly warn against keying identity on X-Remote-User-Name"
    )
    assert not uname_violations, (
        "X-Remote-User-Name referenced without prohibition/display-only warning (or endorsed for auth):\n"
        + "\n".join(uname_violations)
    )

    # Persistent paths
    for label, text in (("docs/03", doc3), ("docs/04", doc4), ("docs/08", doc8)):
        assert "/data/sharehouse.db" in text, f"{label} missing /data/sharehouse.db"
        assert "/data/vault.db" in text, f"{label} missing /data/vault.db"
    for label, text in (("docs/03", doc3), ("docs/04", doc4), ("docs/05", doc5), ("docs/08", doc8)):
        assert "/data/attachments" in text, f"{label} missing /data/attachments"
    for label, text in (("docs/03", doc3), ("docs/07", doc7), ("docs/08", doc8)):
        assert "/share/sharehouse/bank_imports" in text, f"{label} missing /share/sharehouse/bank_imports"
    assert re.search(r"/data(?:/|\{/)", apparmor_text) and re.search(
        r"/share(?:/|\{/)", apparmor_text
    ), "specs/apparmor.txt must reference /data/ and /share/"

    # All 4 RBAC roles in docs/04, docs/08, specs/schema.sql, specs/openapi.yaml
    for label, text in (
        ("docs/04", doc4),
        ("docs/08", doc8),
        ("specs/schema.sql", schema_sql_text),
        ("specs/openapi.yaml", openapi_text),
    ):
        missing_roles = [r for r in sorted(e2e.RBAC_ROLES) if not re.search(rf"\b{r}\b", text)]
        assert not missing_roles, f"{label} missing RBAC roles: {missing_roles}"

    # API base path and health endpoints
    effective_paths = e2e.get_effective_openapi_paths(openapi_spec)
    assert "/api/v1/health" in effective_paths, "specs/openapi.yaml must expose /api/v1/health"
    assert "/api/health" in effective_paths or "/api/health" in openapi_text, (
        "specs/openapi.yaml must reference /api/health watchdog alias"
    )
    for label, text in (("docs/03", doc3), ("docs/08", doc8)):
        assert "/api/v1" in text and "/api/health" in text, f"{label} must document /api/v1 and /api/health"


# ---------------------------------------------------------------------------
# 3.3 — Contract #2: ExtractedBill Cross-Document Alignment
# ---------------------------------------------------------------------------


def test_contract2_extracted_bill_alignment(
    docs_dir: Path,
    specs_dir: Path,
    bill_extraction_schema: dict[str, Any],
    e2e: Any,
) -> None:
    props = bill_extraction_schema.get("properties", {})
    missing_fields = [f for f in e2e.BILL_REQUIRED_FIELDS if f not in props]
    assert not missing_fields, f"bill-extraction.schema.json missing fields: {missing_fields}"

    doc5 = _read(docs_dir / "05-email-ingestion-and-bill-parsing.md")
    doc6 = _read(docs_dir / "06-financial-ledger-and-splitting-engine.md")
    doc8 = _read(docs_dir / "08-data-model-and-api-contracts.md")
    openapi_text = _read(specs_dir / "openapi.yaml")

    for label, text in (("docs/05", doc5), ("docs/06", doc6), ("docs/08", doc8)):
        missing_money = [f for f in e2e.BILL_MONETARY_FIELDS if f not in text]
        assert not missing_money, f"{label} missing Contract #2 monetary field names: {missing_money}"

    assert "new_charges_cents" in openapi_text and "total_amount_due_cents" in openapi_text, (
        "specs/openapi.yaml must align with ExtractedBill *_cents monetary fields"
    )


# ---------------------------------------------------------------------------
# 3.4 — Contract #3: BankTransactionEvent Bus Cross-Document Alignment
# ---------------------------------------------------------------------------


def test_contract3_bank_transaction_event_alignment(
    docs_dir: Path,
    specs_dir: Path,
    bank_tx_event_schema: dict[str, Any],
    schema_sql_text: str,
    e2e: Any,
) -> None:
    props = bank_tx_event_schema.get("properties", {})
    missing_fields = [f for f in e2e.BANK_REQUIRED_FIELDS if f not in props]
    assert not missing_fields, f"bank-transaction-event.schema.json missing fields: {missing_fields}"

    doc7 = _read(docs_dir / "07-australian-banking-and-reconciliation.md")
    doc8 = _read(docs_dir / "08-data-model-and-api-contracts.md")
    openapi_text = _read(specs_dir / "openapi.yaml")
    doc8_or_openapi = doc8 + "\n" + openapi_text

    missing_in_doc7 = [a for a in sorted(e2e.BANK_SOURCE_ADAPTERS) if a not in doc7]
    assert not missing_in_doc7, f"docs/07 missing BankTransactionEvent source_adapters: {missing_in_doc7}"

    missing_in_m5 = [a for a in sorted(e2e.BANK_SOURCE_ADAPTERS) if a not in doc8_or_openapi]
    assert not missing_in_m5, f"docs/08 + openapi.yaml missing BankTransactionEvent source_adapters: {missing_in_m5}"

    for label, text in (("docs/07", doc7), ("docs/08", doc8), ("specs/schema.sql", schema_sql_text)):
        assert "PRIVATE_QUARANTINE" in text and "SHARED_HOUSE" in text, (
            f"{label} must reference both PRIVATE_QUARANTINE and SHARED_HOUSE"
        )

    window_re = re.compile(r"(±\s*3|\+/-\s*3|3[- ]day)", re.IGNORECASE)
    for label, text in (("docs/07", doc7), ("docs/08", doc8)):
        missing_status = [s for s in sorted(e2e.BANK_TX_STATUSES) if s not in text]
        assert not missing_status, f"{label} missing BankTransactionEvent statuses: {missing_status}"
        assert window_re.search(text), f"{label} must document ±3-day cross-source upgrade window"


# ---------------------------------------------------------------------------
# 3.5 — Contract #4: Financial Ledger & Integer-Minor-Unit Alignment
# ---------------------------------------------------------------------------


def test_contract4_financial_ledger_alignment(
    docs_dir: Path,
    schema_sql_text: str,
    sqlite_file_db: sqlite3.Connection,
    e2e: Any,
) -> None:
    float_types = ("REAL", "FLOAT", "DOUBLE", "NUMERIC", "DECIMAL")
    monetary_re = re.compile(
        r"(_cents$|_micro_units$|amount|balance|charge|tax|gst|debit|credit|price|cost|total|fee|rent|share|principal)",
        re.IGNORECASE,
    )
    non_monetary_re = re.compile(
        r"(score|ratio|weight|percent|pct|quantity|rate|hours|days|count|threshold|confidence|similarity|"
        r"type|status|method|currency|ref|id|name|note|desc|usage|kwh|mj|kl|volume|meter|effort|points|duration)",
        re.IGNORECASE,
    )

    bad_cols: list[str] = []
    for tbl in e2e.list_tables(sqlite_file_db):
        for col in e2e.table_columns(sqlite_file_db, tbl):
            cname = col["name"]
            ctype = col["type"]
            if cname.lower().endswith(("_cents", "_micro_units")):
                if "INT" not in ctype:
                    bad_cols.append(f"{tbl}.{cname} ({ctype})")
            elif monetary_re.search(cname) and not non_monetary_re.search(cname):
                if any(ft in ctype for ft in float_types):
                    bad_cols.append(f"{tbl}.{cname} ({ctype})")
    assert not bad_cols, f"Floating-point monetary columns found in specs/schema.sql: {bad_cols}"

    doc6 = _read(docs_dir / "06-financial-ledger-and-splitting-engine.md")
    doc8 = _read(docs_dir / "08-data-model-and-api-contracts.md")

    for label, text in (("docs/06", doc6), ("docs/08", doc8), ("specs/schema.sql", schema_sql_text)):
        missing_pol = [p for p in sorted(e2e.VACANCY_POLICIES) if p not in text]
        assert not missing_pol, f"{label} missing vacancy policies: {missing_pol}"

    for label, text in (("docs/06", doc6), ("docs/08", doc8)):
        assert "cent_debt" in text, f"{label} must reference cent_debt counter"
        assert re.search(r"\bHamilton\b", text, re.IGNORECASE), f"{label} must reference Hamilton rounding"


# ---------------------------------------------------------------------------
# 3.6 — Contract #5: HA Events, MQTT Discovery & Actionable Notifications
# ---------------------------------------------------------------------------


def test_contract5_ha_events_mqtt_and_notifications(docs_dir: Path, e2e: Any) -> None:
    doc3 = _read(docs_dir / "03-ha-addon-platform-architecture.md")
    doc4 = _read(docs_dir / "04-security-privacy-and-auth.md")
    doc8 = _read(docs_dir / "08-data-model-and-api-contracts.md")

    for label, text in (("docs/03", doc3), ("docs/08", doc8)):
        missing_events = [ev for ev in e2e.CUSTOM_HA_EVENTS if ev not in text]
        assert not missing_events, f"{label} missing Contract #5 HA custom events: {missing_events}"

    mqtt_topic_re = re.compile(
        r"homeassistant/(?:<component>|\{component\}|[a-z_]+)/sharehouse_(?:<object_id>|\{object_id\}|[a-z0-9_<>{}]+)/config"
    )
    sh_action_re = re.compile(r"SH_(?:<DOMAIN>|[A-Z]+)_(?:<ENTITY_ID>|[A-Za-z0-9_<>]+)_(?:<ACTION>|[A-Z_]+)")

    for label, text in (("docs/03", doc3), ("docs/08", doc8)):
        assert mqtt_topic_re.search(text), f"{label} missing MQTT Discovery topic pattern"
        assert "sharehouse_hub" in text and "sharehouse_resident_" in text, (
            f"{label} must specify sharehouse_hub parent and sharehouse_resident_ child devices"
        )
        assert sh_action_re.search(text), f"{label} missing SH_<DOMAIN>_<ENTITY_ID>_<ACTION> format"

    assert "context.user_id" in (doc3 + "\n" + doc4) and "context.user_id" in doc8, (
        "Actionable notification handler must document context.user_id verification in docs/03|04 and docs/08"
    )
    three_actions_re = re.compile(
        r"(max(?:imum)?\s*(?:of\s*)?3|3[- ]+actions?|three[- ]+actions?)",
        re.IGNORECASE,
    )
    assert three_actions_re.search(doc3 + "\n" + doc4) and three_actions_re.search(doc8), (
        "Actionable notifications must document Android 3-action limit in docs/03|04 and docs/08"
    )


# ---------------------------------------------------------------------------
# 3.7 — Contract #6: Zero Placeholders, Verified URLs & Non-Contradiction
# ---------------------------------------------------------------------------


def test_contract6_zero_placeholder_text(
    all_deliverable_paths: list[Path], e2e: Any
) -> None:
    all_violations: list[str] = []
    for path in all_deliverable_paths:
        assert path.exists(), f"Missing deliverable: {path}"
        all_violations.extend(e2e.scan_placeholders(path))
    assert not all_violations, "Forbidden placeholder text found:\n" + "\n".join(all_violations)


def test_contract6_verified_urls_in_research_docs(
    research_doc_paths: list[Path], e2e: Any
) -> None:
    failures: list[str] = []

    for doc_path in research_doc_paths:
        raw_text = _read(doc_path)
        prose = e2e.strip_markdown_non_prose(raw_text)
        urls = _extract_https_urls(prose)

        verified_urls: set[str] = set()
        for url in urls:
            parsed = urllib.parse.urlparse(url)
            host = parsed.hostname or ""
            if parsed.scheme != "https" or "." not in host or "..." in url:
                continue
            if not _is_placeholder_host(host, e2e.PLACEHOLDER_HOSTS):
                verified_urls.add(url)

        if len(verified_urls) < 3:
            failures.append(
                f"{doc_path.name}: only {len(verified_urls)} verified non-placeholder https:// URLs found (need >= 3)"
            )

        # Inside References / Sources sections, placeholder URLs are strictly forbidden
        ref_section = _extract_references_sections(prose)
        if ref_section:
            ref_urls = _extract_https_urls(ref_section)
            bad_ref_urls = [
                u
                for u in ref_urls
                if _is_placeholder_host(urllib.parse.urlparse(u).hostname or "", e2e.PLACEHOLDER_HOSTS)
            ]
            if bad_ref_urls:
                failures.append(
                    f"{doc_path.name}: placeholder URLs found in Sources/References section: {bad_ref_urls}"
                )

    assert not failures, "Research citation verification failed:\n" + "\n".join(failures)


def test_contract6_no_excluded_tech_contradictions(
    docs_dir: Path, specs_dir: Path
) -> None:
    config_text = _read(specs_dir / "config.yaml")
    openapi_text = _read(specs_dir / "openapi.yaml")
    for label, text in (("specs/config.yaml", config_text), ("specs/openapi.yaml", openapi_text)):
        assert not re.search(r"\b(PyMuPDF|fitz)\b", text, re.IGNORECASE), (
            f"{label} must not reference excluded AGPL PyMuPDF/fitz"
        )

    doc7 = _read(docs_dir / "07-australian-banking-and-reconciliation.md")
    assert re.search(r"ePayments\s+Code", doc7, re.IGNORECASE) and "12.2" in doc7, (
        "docs/07 must cite ASIC ePayments Code Clause 12.2"
    )
    assert re.search(r"screen[- ]?scrap", doc7, re.IGNORECASE), (
        "docs/07 must explicitly address and ban screen-scraping"
    )
