"""Tier 1: Deliverable presence, syntax validity, HA 2026 manifests, JSON Schemas, SQLite DDL & OpenAPI 3.1.0.

Opaque-box tests derived strictly from ORIGINAL_REQUEST.md and PROJECT.md.
Never uses pytest.skip for missing deliverables — all absences fail loudly.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.tier1

_REQUIRED_DELIVERABLES: tuple[str, ...] = (
    "README.md",
    "docs/01-research-and-product-vision.md",
    "docs/02-user-personas-ux-and-governance.md",
    "docs/03-ha-addon-platform-architecture.md",
    "docs/04-security-privacy-and-auth.md",
    "docs/05-email-ingestion-and-bill-parsing.md",
    "docs/06-financial-ledger-and-splitting-engine.md",
    "docs/07-australian-banking-and-reconciliation.md",
    "docs/08-data-model-and-api-contracts.md",
    "docs/09-implementation-roadmap-and-testing-plan.md",
    "specs/config.yaml",
    "specs/apparmor.txt",
    "specs/repository.yaml",
    "specs/bill-extraction.schema.json",
    "specs/vendor-template-example.yaml",
    "specs/bank-transaction-event.schema.json",
    "specs/schema.sql",
    "specs/openapi.yaml",
)


# ---------------------------------------------------------------------------
# Group 1.1 — Deliverable Presence, Encoding & Substantive Content
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel_path", _REQUIRED_DELIVERABLES)
def test_all_18_deliverables_exist_and_non_empty(workspace_root: Path, rel_path: str) -> None:
    target = workspace_root / rel_path
    assert target.exists() and target.is_file(), f"Missing required deliverable: {target}"
    content = target.read_text(encoding="utf-8")
    byte_len = len(content.encode("utf-8"))

    if rel_path.startswith("docs/"):
        assert byte_len >= 2000, f"{rel_path} is too short ({byte_len} bytes < 2000)"
        headings = re.findall(r"^#{1,6}\s+\S+", content, flags=re.MULTILINE)
        assert len(headings) >= 3, f"{rel_path} has fewer than 3 Markdown headings ({len(headings)})"
    elif rel_path == "README.md":
        assert byte_len >= 1000, f"README.md is too short ({byte_len} bytes < 1000)"
    elif rel_path == "specs/repository.yaml":
        assert byte_len >= 60, f"specs/repository.yaml is too short ({byte_len} bytes < 60)"
    else:
        assert byte_len >= 200, f"{rel_path} is too short ({byte_len} bytes < 200)"


def test_deprecated_build_yaml_absent(workspace_root: Path, specs_dir: Path) -> None:
    assert specs_dir.is_dir() and (specs_dir / "config.yaml").exists(), (
        f"Workspace specs/config.yaml missing in {specs_dir}; cannot verify build.yaml absence on empty workspace"
    )
    assert not (workspace_root / "build.yaml").exists(), (
        "Deprecated build.yaml must NOT exist at workspace root (Supervisor 2026.04 deprecation)"
    )
    assert not (specs_dir / "build.yaml").exists(), (
        "Deprecated specs/build.yaml must NOT exist (Supervisor 2026.04 deprecation)"
    )


# ---------------------------------------------------------------------------
# Group 1.2 — specs/config.yaml (HA 2026 Manifest & 8/8 Security Contract)
# ---------------------------------------------------------------------------


def test_config_yaml_identity_and_string_version(config_yaml: dict[str, Any]) -> None:
    assert config_yaml.get("slug") == "sharehouse", f"Expected slug 'sharehouse', got {config_yaml.get('slug')!r}"
    assert isinstance(config_yaml.get("name"), str) and config_yaml["name"].strip()
    assert isinstance(config_yaml.get("description"), str) and config_yaml["description"].strip()

    version = config_yaml.get("version")
    assert type(version) is str, (
        f"config.yaml version MUST be a quoted YAML string (not {type(version).__name__}: {version!r})"
    )
    assert re.match(r"^\d+\.\d+\.\d+", version), f"config.yaml version should be semver, got {version!r}"


def test_config_yaml_2026_architectures_only(config_yaml: dict[str, Any], e2e: Any) -> None:
    arch = config_yaml.get("arch")
    assert isinstance(arch, list), f"config.yaml arch must be a list, got {type(arch).__name__}"
    arch_set = set(arch)
    assert arch_set == set(e2e.REQUIRED_ARCHS), (
        f"config.yaml arch must be strictly {sorted(e2e.REQUIRED_ARCHS)}, got {sorted(arch_set)}"
    )
    assert not (arch_set & set(e2e.FORBIDDEN_ARCHS)), (
        f"32-bit architectures are prohibited in HA 2026: {arch_set & set(e2e.FORBIDDEN_ARCHS)}"
    )


def test_config_yaml_ingress_and_external_portal(config_yaml: dict[str, Any]) -> None:
    assert config_yaml.get("init") is False, "init must be false for S6-Overlay v3"
    assert config_yaml.get("ingress") is True, "ingress must be true"
    assert config_yaml.get("ingress_port") == 8099, "ingress_port must be 8099"
    assert config_yaml.get("ingress_stream") is True, "ingress_stream must be true"
    assert config_yaml.get("panel_admin") is False, "panel_admin must be false so non-admin housemates can access UI"

    ports = config_yaml.get("ports")
    assert isinstance(ports, dict), "ports must be a mapping declaring opt-in 8098/tcp"
    assert "8098/tcp" in ports, "ports must declare '8098/tcp'"
    assert ports["8098/tcp"] is None, "ports['8098/tcp'] must be null (disabled by default)"
    assert "8099/tcp" not in ports and "8099/udp" not in ports, (
        f"Ingress port 8099 MUST NOT be published in config.yaml ports: {ports!r}"
    )
    non_null_ports = {k: v for k, v in ports.items() if v is not None}
    assert not non_null_ports, (
        f"All config.yaml ports must default to null (opt-in only), got exposed: {non_null_ports!r}"
    )


def test_config_yaml_security_8_of_8_hardening(config_yaml: dict[str, Any]) -> None:
    assert config_yaml.get("host_network", False) is False, "host_network must not be true"
    assert config_yaml.get("apparmor") is True, "config.yaml must explicitly set apparmor: true"
    assert config_yaml.get("full_access", False) is False, "full_access must not be true"
    assert config_yaml.get("docker_api", False) is False, "docker_api must not be true"
    for flag in ("host_pid", "host_ipc", "host_dbus", "kernel_modules"):
        assert config_yaml.get(flag, False) is False, (
            f"{flag} must not be true (breaks 8/8 Supervisor security rating)"
        )
    assert not config_yaml.get("privileged"), "privileged capabilities must not be requested"
    assert config_yaml.get("hassio_role") not in {"manager", "admin"}, (
        f"hassio_role must not be manager/admin (got {config_yaml.get('hassio_role')!r})"
    )
    assert "codenotary" not in config_yaml, "Deprecated codenotary field must not appear in config.yaml"


def test_config_yaml_backup_watchdog_services_and_mounts(config_yaml: dict[str, Any], e2e: Any) -> None:
    assert config_yaml.get("backup") == "cold", f"v1.0 backup mode must be 'cold', got {config_yaml.get('backup')!r}"
    assert config_yaml.get("timeout") == 30, f"timeout must be 30, got {config_yaml.get('timeout')!r}"
    assert config_yaml.get("tmpfs"), "tmpfs must be enabled (truthy) per F07"
    assert config_yaml.get("homeassistant_api") is True, "homeassistant_api must be true"

    services = config_yaml.get("services") or []
    assert isinstance(services, list) and "mqtt:want" in services, (
        f"services must include 'mqtt:want', got {services!r}"
    )

    watchdog = config_yaml.get("watchdog")
    assert isinstance(watchdog, str) and "8099" in watchdog and "/api/health" in watchdog, (
        f"watchdog must reference port 8099 and /api/health, got {watchdog!r}"
    )

    mounts = e2e.normalize_ha_map(config_yaml.get("map") or [])
    assert "share" in mounts and mounts["share"] is False, (
        f"config.yaml map must mount 'share' read-write (for /share/sharehouse/bank_imports/), got {mounts!r}"
    )
    assert "app_config" in mounts, (
        f"config.yaml map must declare 'app_config' per F07, got {mounts!r}"
    )


def test_config_yaml_options_and_schema_no_plaintext_secrets(config_yaml: dict[str, Any]) -> None:
    options = config_yaml.get("options")
    schema = config_yaml.get("schema")
    assert isinstance(options, dict), "config.yaml options must be a mapping"
    assert isinstance(schema, dict), "config.yaml schema must be a mapping"

    secret_key_re = re.compile(
        r"(?:^|[_-])(password|passwd|passphrase|pass|pwd|secret|token|api_key|apikey|pat|"
        r"private_key|oauth_secret|client_secret|credential|credentials|auth_key|access_key|"
        r"master_key|encryption_key|hmac_key|signing_key|webhook_key)(?:$|[_-])",
        re.IGNORECASE,
    )
    non_secret_meta_re = re.compile(
        r"(?:^|[_-])(?:ttl|minutes|hours|days|seconds|enabled|mode|count|max|min|length|timeout|"
        r"path|file|dir|interval|rotation|expiry|policy|"
        r"threshold|confidence|limit|budget|backend|store|provider|bridge|header|algorithm|kdf|source|ref)"
        r"(?:[_-](?:ttl|minutes|hours|days|seconds|enabled|mode|count|max|min|length|timeout|limit|policy))?$",
        re.IGNORECASE,
    )
    password_type_re = re.compile(r"^password(?:\([^)]*\))?\??$", re.IGNORECASE)

    def _normalize_key(k: str) -> str:
        s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", k)
        return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)

    def _is_secret_key(k: str) -> bool:
        norm = _normalize_key(k)
        return bool(secret_key_re.search(norm)) and not bool(non_secret_meta_re.search(norm))

    def _walk_options(node: Any, prefix: str = "") -> list[str]:
        bad: list[str] = []
        if isinstance(node, dict):
            for k, v in node.items():
                key_str = str(k)
                path = f"{prefix}.{key_str}" if prefix else key_str
                if _is_secret_key(key_str):
                    bad.append(f"options.{path}={v!r}")
                bad.extend(_walk_options(v, path))
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                bad.extend(_walk_options(item, f"{prefix}[{idx}]"))
        return bad

    def _walk_schema(node: Any, prefix: str = "") -> list[str]:
        bad: list[str] = []
        if isinstance(node, dict):
            for k, v in node.items():
                key_str = str(k)
                path = f"{prefix}.{key_str}" if prefix else key_str
                if _is_secret_key(key_str):
                    bad.append(f"schema.{path}={v!r}")
                elif isinstance(v, str) and password_type_re.match(v.strip()):
                    bad.append(f"schema.{path}={v!r} (plaintext password schema type)")
                bad.extend(_walk_schema(v, path))
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                if isinstance(item, str) and password_type_re.match(item.strip()):
                    bad.append(f"schema.{prefix}[{idx}]={item!r} (plaintext password schema type)")
                else:
                    bad.extend(_walk_schema(item, f"{prefix}[{idx}]"))
        return bad

    leaked = _walk_options(options) + _walk_schema(schema)
    assert not leaked, (
        f"Secret fields/types must be stored in /data/vault.db, never in config.yaml options/schema: {leaked}"
    )


# ---------------------------------------------------------------------------
# Group 1.3 — specs/repository.yaml
# ---------------------------------------------------------------------------


def test_repository_yaml_valid_ha_store_manifest(repository_yaml: dict[str, Any]) -> None:
    assert isinstance(repository_yaml.get("name"), str) and repository_yaml["name"].strip()
    url = repository_yaml.get("url")
    assert isinstance(url, str) and url.startswith("https://"), (
        f"repository.yaml url must be an https:// URL, got {url!r}"
    )
    assert isinstance(repository_yaml.get("maintainer"), str) and repository_yaml["maintainer"].strip()
    assert "codenotary" not in repository_yaml, "Deprecated codenotary field must not appear in repository.yaml"


# ---------------------------------------------------------------------------
# Group 1.4 — specs/apparmor.txt
# ---------------------------------------------------------------------------


def test_apparmor_profile_syntax_and_required_rules(apparmor_text: str) -> None:
    # Strip comments FIRST while preserving AppArmor `#include` directives
    non_comment = "\n".join(
        line if re.match(r"^\s*#include\b", line) else line.split("#", 1)[0]
        for line in apparmor_text.splitlines()
    )

    assert "tunables/global" in non_comment, "apparmor.txt must include <tunables/global>"
    assert "abstractions/base" in non_comment, "apparmor.txt must include <abstractions/base>"
    assert re.search(r"\bprofile\s+sharehouse\b", non_comment), (
        "apparmor.txt must declare `profile sharehouse`"
    )

    # Running brace nesting depth check (allows {,**} alternations, catches inverted '} ... {')
    depth = 0
    max_depth = 0
    for ch in non_comment:
        if ch == "{":
            depth += 1
            max_depth = max(max_depth, depth)
        elif ch == "}":
            depth -= 1
            assert depth >= 0, "Inverted/unmatched closing '}' brace in apparmor.txt"
    assert max_depth >= 1 and depth == 0, (
        f"Unbalanced braces in apparmor.txt: max_depth={max_depth}, final_depth={depth}"
    )

    # Split comment-stripped AppArmor body into individual statements (handling multi-rule lines,
    # quoted paths, and inline path brace alternations like /data/{**,} or /etc/{file,other})
    body_no_includes = "\n".join(
        "" if re.match(r"^\s*#?include\b", line) else line for line in non_comment.splitlines()
    )
    rules: list[str] = []
    buf: list[str] = []
    in_quote = False
    alt_depth = 0
    n_body = len(body_no_includes)
    i = 0
    while i < n_body:
        ch = body_no_includes[i]
        if ch == '"' and (i == 0 or body_no_includes[i - 1] != "\\"):
            in_quote = not in_quote
            buf.append(ch)
        elif not in_quote and ch == "{":
            # Path alternation `{a,b}` / `{**,}` is closed on the same line with no internal whitespace
            close_idx = body_no_includes.find("}", i + 1)
            nl_idx = body_no_includes.find("\n", i + 1)
            is_path_alt = (
                close_idx != -1
                and (nl_idx == -1 or close_idx < nl_idx)
                and not re.search(r"\s", body_no_includes[i + 1 : close_idx])
                and i > 0
                and not body_no_includes[i - 1].isspace()
            )
            if is_path_alt:
                alt_depth += 1
                buf.append(ch)
            else:
                stmt = re.sub(r"\s+", " ", "".join(buf)).strip()
                if stmt:
                    rules.append(stmt)
                buf = []
        elif not in_quote and ch == "}":
            if alt_depth > 0:
                alt_depth -= 1
                buf.append(ch)
            else:
                stmt = re.sub(r"\s+", " ", "".join(buf)).strip()
                if stmt:
                    rules.append(stmt)
                buf = []
        elif not in_quote and alt_depth == 0 and ch == ",":
            stmt = re.sub(r"\s+", " ", "".join(buf)).strip()
            if stmt:
                rules.append(stmt)
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail_stmt = re.sub(r"\s+", " ", "".join(buf)).strip()
    if tail_stmt:
        rules.append(tail_stmt)

    non_deny_rules = [r for r in rules if not re.match(r"^(?:audit\s+)?deny\b", r, re.IGNORECASE)]

    data_rw_re = re.compile(
        r'^(?:(?:audit|allow|owner|file)\s+)*"?/data(?:/(?:\*\*?|\{,\*\*\}|\{\*\*,\})|\{/,/\*\*\}|\{/\*\*,/\})"?\s+'
        r"(?=[A-Za-z]*r)(?=[A-Za-z]*w)[A-Za-z]+$"
    )
    share_r_re = re.compile(
        r'^(?:(?:audit|allow|owner|file)\s+)*"?/share(?:/sharehouse(?:/bank_imports)?)?'
        r'(?:/(?:\*\*?|\{,\*\*\}|\{\*\*,\})|\{/,/\*\*\}|\{/\*\*,/\})?"?\s+(?=[A-Za-z]*r)[A-Za-z]+$'
    )
    assert any(data_rw_re.match(r) for r in non_deny_rules), (
        "apparmor.txt must grant /data/** (or /data/{,**} / /data/{**,} / /data{/,/**}) read-write access"
    )
    assert any(share_r_re.match(r) for r in non_deny_rules), (
        "apparmor.txt must grant /share (or /share/sharehouse) read access"
    )

    # Hardening prohibitions (evaluated per rule on comment-stripped text; explicit `deny` rules allowed)
    assert not re.search(
        r"(?:flags\s*=\s*)?\([^)]*\b(?:complain|unconfined)\b", non_comment, re.IGNORECASE
    ), "apparmor.txt must run in enforce mode, not complain or unconfined mode"
    bare_cap_re = re.compile(r"^(?:(?:audit|allow|owner)\s+)*capability$", re.IGNORECASE)
    bare_file_re = re.compile(r"^(?:(?:audit|allow|owner)\s+)*file$", re.IGNORECASE)
    sys_admin_re = re.compile(
        r"^(?:(?:audit|allow|owner)\s+)*capability\s+(?:[a-z0-9_]+\s+)*sys_admin\b",
        re.IGNORECASE,
    )
    sys_ptrace_re = re.compile(
        r"^(?:(?:audit|allow|owner)\s+)*capability\s+(?:[a-z0-9_]+\s+)*sys_ptrace\b",
        re.IGNORECASE,
    )
    root_wild_re = re.compile(
        r'^(?:(?:audit|allow|owner|file)\s+)*"?(?:/\*\*|/\{,\*\*\}|/\{\*\*,\})"?\s+'
        r'(?:[A-Za-z]*[wa][A-Za-z]*|[A-Za-z]*[UuPpCcIi]x[A-Za-z]*|[rwkmlix]{4,})(?:\s+->\s+\S+)?$'
    )
    assert not any(bare_cap_re.match(r) for r in non_deny_rules), (
        "apparmor.txt must not grant bare `capability,` (grants all Linux capabilities)"
    )
    assert not any(bare_file_re.match(r) for r in non_deny_rules), (
        "apparmor.txt must not grant bare `file,` (grants unrestricted full-filesystem RWX)"
    )
    assert not any(sys_admin_re.match(r) for r in non_deny_rules), (
        "apparmor.txt must not grant capability sys_admin"
    )
    assert not any(sys_ptrace_re.match(r) for r in non_deny_rules), (
        "apparmor.txt must not grant capability sys_ptrace"
    )
    assert not any(root_wild_re.match(r) for r in non_deny_rules), (
        "apparmor.txt must not grant unrestricted root wildcard /** write/append, unconfined execute, or broad access"
    )


# ---------------------------------------------------------------------------
# Group 1.5 — specs/vendor-template-example.yaml
# ---------------------------------------------------------------------------


def test_vendor_template_yaml_structure_and_regex_compilation(
    vendor_template_yaml: dict[str, Any], e2e: Any
) -> None:
    dumped = str(vendor_template_yaml)
    assert "AUD" in dumped or re.search(r"\bAU\b|Australia", dumped, re.IGNORECASE), (
        "vendor-template-example.yaml should represent an Australian (AUD) utility template"
    )
    assert any(cat in dumped.lower() for cat in e2e.BILL_CATEGORIES), (
        "vendor-template-example.yaml must reference a canonical bill category"
    )
    assert re.search(r"bpay|biller_code|nmi|mirn|gst", dumped, re.IGNORECASE), (
        "vendor-template-example.yaml must extract Australian billing identifiers (BPAY/NMI/MIRN/GST)"
    )

    regex_key_re = re.compile(r"(regex|pattern|match|expr|expression|^re$)", re.IGNORECASE)
    nested_expr_key_re = re.compile(
        r"^(?:expr|expression|pattern|regex|re|value|raw|src|source)$", re.IGNORECASE
    )
    plural_pattern_map_re = re.compile(r"(regex(?:es)?|patterns?)$", re.IGNORECASE)
    non_regex_meta_key_re = re.compile(
        r"^(?:flags?|mode|type|group|format|description|name|comment|note|example|unit|currency|default|transform|cast|optional|required)$",
        re.IGNORECASE,
    )
    looks_like_regex_re = re.compile(r"\\[dswDSW]|[\(\[\^\$]")
    compiled_count = 0
    compiled_locs: set[str] = set()

    def _compile_or_fail(pat: str, loc: str) -> None:
        nonlocal compiled_count
        if loc in compiled_locs:
            return
        try:
            re.compile(pat)
            compiled_locs.add(loc)
            compiled_count += 1
        except re.error as exc:
            pytest.fail(f"Invalid regex at {loc}: {pat!r} -> {exc}")

    def _walk(node: Any, path: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                key_str = str(k)
                sub_path = f"{path}.{key_str}" if path else key_str
                if regex_key_re.search(key_str):
                    if isinstance(v, str) and v.strip():
                        _compile_or_fail(v, sub_path)
                        continue
                    elif isinstance(v, list):
                        for idx, elem in enumerate(v):
                            if isinstance(elem, str) and elem.strip():
                                _compile_or_fail(elem, f"{sub_path}[{idx}]")
                            else:
                                _walk(elem, f"{sub_path}[{idx}]")
                        continue
                    elif isinstance(v, dict):
                        is_pattern_map = bool(plural_pattern_map_re.search(key_str))
                        for sub_k, sub_v in v.items():
                            sub_k_str = str(sub_k)
                            if isinstance(sub_v, str) and sub_v.strip():
                                if nested_expr_key_re.match(sub_k_str) or (
                                    is_pattern_map and not non_regex_meta_key_re.match(sub_k_str)
                                ):
                                    _compile_or_fail(sub_v, f"{sub_path}.{sub_k_str}")
                                    continue
                            _walk(sub_v, f"{sub_path}.{sub_k_str}")
                        continue
                _walk(v, sub_path)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")

    def _walk_fields_fallback(node: Any, path: str = "", in_fields: bool = False) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                key_str = str(k)
                sub_path = f"{path}.{key_str}" if path else key_str
                child_in_fields = in_fields or key_str.lower() in {"fields", "extractors"}
                if in_fields and not non_regex_meta_key_re.match(key_str):
                    if isinstance(v, str) and v.strip() and looks_like_regex_re.search(v):
                        _compile_or_fail(v, sub_path)
                        continue
                    elif isinstance(v, list):
                        for idx, elem in enumerate(v):
                            if isinstance(elem, str) and elem.strip() and looks_like_regex_re.search(elem):
                                _compile_or_fail(elem, f"{sub_path}[{idx}]")
                            else:
                                _walk_fields_fallback(elem, f"{sub_path}[{idx}]", child_in_fields)
                        continue
                _walk_fields_fallback(v, sub_path, child_in_fields)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk_fields_fallback(item, f"{path}[{idx}]", in_fields)

    _walk(vendor_template_yaml)
    if compiled_count < 3:
        _walk_fields_fallback(vendor_template_yaml)
    assert compiled_count >= 3, (
        f"Expected at least 3 compilable regex patterns in vendor-template-example.yaml, found {compiled_count}"
    )


# ---------------------------------------------------------------------------
# Group 1.6 — specs/bill-extraction.schema.json (Draft 2020-12 + Valid Payloads)
# ---------------------------------------------------------------------------


def test_bill_schema_valid_draft_2020_12_meta_schema(
    bill_extraction_schema: dict[str, Any], e2e: Any
) -> None:
    meta = bill_extraction_schema.get("$schema", "")
    assert meta == "https://json-schema.org/draft/2020-12/schema", (
        f"bill-extraction.schema.json must declare Draft 2020-12 $schema, got {meta!r}"
    )
    meta_errors = e2e.check_meta_schema_2020_12(bill_extraction_schema)
    assert meta_errors == [], f"Draft 2020-12 meta-schema errors: {meta_errors}"


def test_bill_schema_declares_all_contract2_properties_and_enums(
    bill_extraction_schema: dict[str, Any], e2e: Any
) -> None:
    props = bill_extraction_schema.get("properties", {})
    required = set(bill_extraction_schema.get("required", []))

    missing_props = [f for f in e2e.BILL_REQUIRED_FIELDS if f not in props]
    assert not missing_props, f"bill-extraction.schema.json missing properties: {missing_props}"

    # All 19 scalar core fields (plus nested objects if required) must be required
    core_required = set(e2e.BILL_REQUIRED_FIELDS) - {"utility_identifiers", "usage"}
    missing_req = sorted(core_required - required)
    assert not missing_req, f"bill-extraction.schema.json missing required fields: {missing_req}"

    for mfield in e2e.BILL_MONETARY_FIELDS:
        types = e2e.extract_schema_types(bill_extraction_schema, props[mfield])
        assert types == {"integer"}, (
            f"Bill monetary field {mfield} must be strictly non-nullable integer (no float/string/null), got types={types}"
        )

    tax_node = e2e.resolve_schema_node(bill_extraction_schema, props["tax_cents"])
    assert tax_node.get("minimum") == 0 and "exclusiveMinimum" not in tax_node, (
        f"tax_cents must explicitly declare minimum: 0 (GST-free AU water/council, rejecting negatives): {tax_node}"
    )

    enum_checks = [
        ("category", e2e.BILL_CATEGORIES),
        ("meter_read_type", e2e.METER_READ_TYPES),
        ("payment_method", e2e.PAYMENT_METHODS),
        ("extraction_tier", e2e.EXTRACTION_TIERS),
        ("validation_status", e2e.VALIDATION_STATUSES),
    ]
    for field_name, expected_set in enum_checks:
        actual_enum = e2e.extract_schema_enum(bill_extraction_schema, props[field_name])
        assert actual_enum is not None and set(expected_set).issubset(actual_enum), (
            f"bill-extraction.schema.json {field_name} enum mismatch: expected {sorted(expected_set)}, got {actual_enum}"
        )

    pay_props = e2e.extract_schema_properties(bill_extraction_schema, props["payment_refs"])
    for pkey in ("bpay_biller_code", "bpay_crn", "bpay_crn_type", "bsb", "account_number", "payid_type", "payid_value", "iban", "epc_qr_ref", "qrr_ref"):
        assert pkey in pay_props, f"payment_refs missing expected Contract #2 field: {pkey}"

    util_props = e2e.extract_schema_properties(bill_extraction_schema, props["utility_identifiers"])
    for ukey in ("nmi", "mirn_dpi", "account_ref", "invoice_number"):
        assert ukey in util_props, f"utility_identifiers missing expected Contract #2 field: {ukey}"

    usage_props = e2e.extract_schema_properties(bill_extraction_schema, props["usage"])
    assert "quantity" in usage_props and "unit" in usage_props, "usage must declare quantity and unit"
    unit_enum = e2e.extract_schema_enum(bill_extraction_schema, usage_props["unit"])
    assert unit_enum is not None and set(e2e.USAGE_UNITS).issubset(unit_enum), (
        f"usage.unit enum mismatch: expected {sorted(e2e.USAGE_UNITS)}, got {unit_enum}"
    )


def test_bill_schema_accepts_canonical_au_and_eu_payloads(
    bill_extraction_schema: dict[str, Any], e2e: Any
) -> None:
    payloads = [
        # 1. AU Electricity (10% GST, BPAY fixed CRN, NMI, kWh)
        e2e.make_valid_bill_payload(bill_extraction_schema),
        # 2. AU Water (GST-free tax_cents=0, carried-over arrears, kL)
        e2e.make_valid_bill_payload(
            bill_extraction_schema,
            vendor_name="Sydney Water",
            category="water",
            new_charges_cents=18500,
            previous_balance_cents=12000,
            payments_received_cents=6000,
            adjustments_credits_cents=-500,
            tax_cents=0,
            total_amount_due_cents=24000,
            payment_refs={"bpay_biller_code": "16535", "bpay_crn": "900012345", "bpay_crn_type": "variable"},
            utility_identifiers={"account_ref": "SW-778899", "invoice_number": "SW-2026-Q2"},
            usage={"quantity": 41.2, "unit": "kL"},
        ),
        # 3. AU Gas (estimated read, direct_debit, MIRN/DPI, MJ)
        e2e.make_valid_bill_payload(
            bill_extraction_schema,
            vendor_name="AGL Gas",
            category="gas",
            meter_read_type="estimated",
            payment_method="direct_debit",
            extraction_tier="local_llm",
            confidence_score=0.84,
            validation_status="WARN",
            utility_identifiers={"mirn_dpi": "5310123456", "account_ref": "AGL-445566"},
            usage={"quantity": 4200.0, "unit": "MJ"},
        ),
        # 4. EU Electricity (EUR, QR deterministic, IBAN + EPC QR ref)
        e2e.make_valid_bill_payload(
            bill_extraction_schema,
            vendor_name="Vattenfall Europe",
            category="electricity",
            currency="EUR",
            extraction_tier="qr_deterministic",
            payment_refs={"iban": "DE89370400440532013000", "epc_qr_ref": "RF18539007547034"},
            utility_identifiers={"account_ref": "VF-112233"},
            usage={"quantity": 290.0, "unit": "kWh"},
        ),
    ]
    results = e2e.validate_json_schema_batch(payloads, bill_extraction_schema)
    for idx, errs in enumerate(results, start=1):
        assert errs == [], f"Valid bill payload #{idx} rejected by bill-extraction.schema.json: {errs}"


# ---------------------------------------------------------------------------
# Group 1.7 — specs/bank-transaction-event.schema.json (Draft 2020-12 + Payloads)
# ---------------------------------------------------------------------------


def test_bank_schema_valid_draft_2020_12_meta_schema(
    bank_tx_event_schema: dict[str, Any], e2e: Any
) -> None:
    meta = bank_tx_event_schema.get("$schema", "")
    assert meta == "https://json-schema.org/draft/2020-12/schema", (
        f"bank-transaction-event.schema.json must declare Draft 2020-12 $schema, got {meta!r}"
    )
    meta_errors = e2e.check_meta_schema_2020_12(bank_tx_event_schema)
    assert meta_errors == [], f"Draft 2020-12 meta-schema errors: {meta_errors}"


def test_bank_schema_declares_all_contract3_properties_and_enums(
    bank_tx_event_schema: dict[str, Any], e2e: Any
) -> None:
    props = bank_tx_event_schema.get("properties", {})
    required = set(bank_tx_event_schema.get("required", []))

    missing_props = [f for f in e2e.BANK_REQUIRED_FIELDS if f not in props]
    assert not missing_props, f"bank-transaction-event.schema.json missing properties: {missing_props}"

    missing_req = [f for f in e2e.BANK_REQUIRED_FIELDS if f not in required]
    assert not missing_req, f"bank-transaction-event.schema.json missing required fields: {missing_req}"

    amt_node = e2e.resolve_schema_node(bank_tx_event_schema, props["amount_cents"])
    amt_types = e2e.extract_schema_types(bank_tx_event_schema, props["amount_cents"])
    assert amt_types == {"integer"}, (
        f"amount_cents must be strictly integer, got types={sorted(amt_types)}"
    )
    amt_min = amt_node.get("minimum")
    amt_excl = amt_node.get("exclusiveMinimum")
    is_strictly_pos = (
        (isinstance(amt_min, (int, float)) and not isinstance(amt_min, bool) and amt_min >= 1)
        or (isinstance(amt_excl, (int, float)) and not isinstance(amt_excl, bool) and amt_excl >= 0)
    )
    assert is_strictly_pos, f"amount_cents must enforce > 0 (minimum>=1 or exclusiveMinimum>=0): {amt_node}"

    rb_types = e2e.extract_schema_types(bank_tx_event_schema, props["running_balance_cents"])
    assert "integer" in rb_types and rb_types <= {"integer", "null"}, (
        f"running_balance_cents must be strictly integer or nullable integer, got types={sorted(rb_types)}"
    )

    adapter_enum = e2e.extract_schema_enum(bank_tx_event_schema, props["source_adapter"])
    assert adapter_enum == set(e2e.BANK_SOURCE_ADAPTERS), (
        f"source_adapter enum must be exact Contract #3 set {sorted(e2e.BANK_SOURCE_ADAPTERS)}, got {adapter_enum}"
    )

    for field_name, expected_set in (
        ("trust_level", e2e.BANK_TRUST_LEVELS),
        ("status", e2e.BANK_TX_STATUSES),
        ("direction", e2e.BANK_DIRECTIONS),
        ("payment_rail", e2e.PAYMENT_RAILS),
        ("visibility_scope", e2e.VISIBILITY_SCOPES),
    ):
        actual = e2e.extract_schema_enum(bank_tx_event_schema, props[field_name])
        assert actual == set(expected_set), (
            f"bank-transaction-event.schema.json {field_name} enum mismatch: expected {sorted(expected_set)}, got {actual}"
        )

    vis_node = e2e.resolve_schema_node(bank_tx_event_schema, props["visibility_scope"])
    assert vis_node.get("default") == "PRIVATE_QUARANTINE", (
        f"visibility_scope MUST declare default: 'PRIVATE_QUARANTINE' (fail-closed Contract #3), got {vis_node!r}"
    )


def test_bank_schema_accepts_canonical_5_channel_payloads(
    bank_tx_event_schema: dict[str, Any], e2e: Any
) -> None:
    memo_280 = ("Osko rent and utilities settlement " + "A" * 260)[:280]
    assert len(memo_280) == 280

    payloads = [
        # 1. Up Bank settled Osko/PayID credit with 280-char memo
        e2e.make_valid_bank_event_payload(
            bank_tx_event_schema,
            description=memo_280,
            osko_reference="RENT-WK14",
        ),
        # 2. Up Bank HELD BPAY debit
        e2e.make_valid_bank_event_payload(
            bank_tx_event_schema,
            event_id=str(uuid.uuid4()),
            dedup_hash=hashlib.sha256(b"up-bpay-held").hexdigest(),
            status="HELD",
            direction="debit",
            amount_cents=18500,
            settled_at=None,
            payment_rail="bpay",
            bpay_biller_code="10652",
            bpay_crn="400012345678",
            osko_reference=None,
            counterparty_name="Origin Energy",
        ),
        # 3. CommBank CSV import with running_balance_cents & null external_tx_id
        e2e.make_valid_bank_event_payload(
            bank_tx_event_schema,
            event_id=str(uuid.uuid4()),
            external_tx_id=None,
            dedup_hash=hashlib.sha256(b"cba-csv-01").hexdigest(),
            source_adapter="csv_import",
            trust_level="authoritative_file",
            running_balance_cents=312450,
            visibility_scope="PRIVATE_QUARANTINE",
        ),
        # 4. Android HA Companion tentative push
        e2e.make_valid_bank_event_payload(
            bank_tx_event_schema,
            event_id=str(uuid.uuid4()),
            external_tx_id=None,
            dedup_hash=hashlib.sha256(b"android-push-01").hexdigest(),
            source_adapter="android_notification",
            trust_level="tentative_push",
            status="PENDING_TENTATIVE",
            settled_at=None,
            running_balance_cents=None,
            visibility_scope="PRIVATE_QUARANTINE",
        ),
        # 5. BankSync CDR PayTo debit
        e2e.make_valid_bank_event_payload(
            bank_tx_event_schema,
            event_id=str(uuid.uuid4()),
            external_tx_id="cdr-banksync-8811",
            dedup_hash=hashlib.sha256(b"banksync-payto-01").hexdigest(),
            source_adapter="banksync",
            trust_level="authoritative_api",
            direction="debit",
            payment_rail="payto",
            osko_reference=None,
        ),
    ]
    results = e2e.validate_json_schema_batch(payloads, bank_tx_event_schema)
    for idx, errs in enumerate(results, start=1):
        assert errs == [], f"Valid bank event payload #{idx} rejected by schema: {errs}"


# ---------------------------------------------------------------------------
# Group 1.8 — specs/schema.sql (SQLite 3 Execution, Tables, Integer Money, Triggers)
# ---------------------------------------------------------------------------


def test_schema_sql_executes_in_memory_and_enables_wal_and_fk(
    schema_sql_text: str,
    sqlite_mem_db: sqlite3.Connection,
    sqlite_file_db: sqlite3.Connection,
    e2e: Any,
) -> None:
    assert re.search(
        r"PRAGMA\s+journal_mode\s*=\s*['\"]?WAL['\"]?", schema_sql_text, re.IGNORECASE
    ), "specs/schema.sql must explicitly configure PRAGMA journal_mode = WAL"
    assert re.search(
        r"PRAGMA\s+foreign_keys\s*=\s*(?:ON|1|TRUE)\b", schema_sql_text, re.IGNORECASE
    ), "specs/schema.sql must explicitly configure PRAGMA foreign_keys = ON (or 1 / TRUE)"

    mem_tables = e2e.list_tables(sqlite_mem_db)
    assert len(mem_tables) >= 12, f"Expected >= 12 domain tables in specs/schema.sql, found {len(mem_tables)}: {mem_tables}"

    wal_mode = sqlite_file_db.execute("PRAGMA journal_mode;").fetchone()[0]
    assert str(wal_mode).lower() == "wal", f"File-backed SQLite journal_mode must be 'wal', got {wal_mode!r}"

    fk_enabled = sqlite_file_db.execute("PRAGMA foreign_keys;").fetchone()[0]
    assert fk_enabled == 1, f"SQLite foreign_keys pragma must be enabled (1), got {fk_enabled!r}"


def test_schema_sql_contains_all_required_f24_domain_tables(
    sqlite_mem_db: sqlite3.Connection, e2e: Any
) -> None:
    required_entities: dict[str, tuple[list[str], list[str]]] = {
        "residents": (["residents", "users", "housemates", "members"], [r"resident"]),
        "rooms": (["rooms"], [r"\broom"]),
        "occupancies": (["occupancies", "resident_occupancies", "tenancies", "room_occupancies"], [r"occupanc|tenanc"]),
        "email_accounts": (["email_accounts", "mailboxes", "email_connections"], [r"email_account|mailbox"]),
        "ingested_emails": (["ingested_emails", "emails", "email_messages"], [r"ingested_email|email_message"]),
        "bills": (["bills", "extracted_bills", "invoices"], [r"\bbills?\b"]),
        "journal_entries": (["journal_entries"], [r"journal_entr"]),
        "ledger_lines": (["ledger_lines", "journal_lines", "ledger_entry_lines"], [r"ledger_line|journal_line"]),
        "bank_connections": (["bank_connections", "bank_accounts", "financial_connections"], [r"bank_(connection|account)"]),
        "bank_transactions": (["bank_transactions", "bank_transaction_events"], [r"bank_transaction"]),
        "reconciliation_links": (["reconciliation_links", "reconciliations", "payment_reconciliations", "bill_reconciliations"], [r"reconcil"]),
        "chores": (["chores", "chore_definitions", "chore_tasks"], [r"chore"]),
        "consumables": (["consumables", "consumable_items", "shared_consumables"], [r"consumable"]),
        "maintenance_issues": (["maintenance_issues", "maintenance_tickets", "maintenance_requests", "maintenance"], [r"maintenance"]),
        "polls_or_notices": (["polls", "house_polls", "notices", "noticeboard_posts"], [r"poll|notice"]),
        "audit_log": (["audit_events", "audit_log", "audit_logs"], [r"audit"]),
    }

    missing: list[str] = []
    for logical, (cands, pats) in required_entities.items():
        if e2e.find_table(sqlite_mem_db, cands, pats) is None:
            missing.append(logical)

    assert not missing, (
        f"specs/schema.sql missing F24 domain tables: {missing}. Actual tables: {e2e.list_tables(sqlite_mem_db)}"
    )

    # Cent-debt counter must exist either as its own table OR as a column on residents
    cent_debt_tbl = e2e.find_table(
        sqlite_mem_db,
        ["cent_debt_counters", "cent_debts", "rounding_balances", "resident_cent_debt"],
        [r"cent_debt|rounding"],
    )
    res_tbl = e2e.find_table(sqlite_mem_db, ["residents", "users", "housemates", "members"])
    res_cent_col = (
        e2e.find_column(sqlite_mem_db, res_tbl, ["cent_debt_micro_units", "cent_debt_micro", "cent_debt"], [r"cent_debt"])
        if res_tbl
        else None
    )
    assert cent_debt_tbl is not None or res_cent_col is not None, (
        "specs/schema.sql must persist Hamilton cent-debt counters (table or column on residents)"
    )


def test_schema_sql_monetary_columns_strictly_integer(
    sqlite_mem_db: sqlite3.Connection, e2e: Any
) -> None:
    float_types = ("REAL", "FLOAT", "DOUBLE", "NUMERIC", "DECIMAL")
    monetary_name_re = re.compile(
        r"(_cents$|_micro_units$|amount|balance|charge|tax|gst|debit|credit|price|cost|total|fee|rent|principal)",
        re.IGNORECASE,
    )
    non_monetary_allow_re = re.compile(
        r"(score|ratio|weight|percent|pct|quantity|rate|hours|days|count|threshold|confidence|similarity|"
        r"type|status|method|currency|ref|id|name|note|desc|usage|kwh|mj|kl|volume|meter|effort|points|duration)",
        re.IGNORECASE,
    )
    financial_table_re = re.compile(
        r"(bill|journal|ledger|bank_transaction|reconcil|settlement|cent_debt|split|payment)",
        re.IGNORECASE,
    )

    violations: list[str] = []
    for tbl in e2e.list_tables(sqlite_mem_db):
        for col in e2e.table_columns(sqlite_mem_db, tbl):
            cname = col["name"]
            ctype = col["type"]
            if cname.lower().endswith(("_cents", "_micro_units")):
                if "INT" not in ctype:
                    violations.append(f"{tbl}.{cname} has non-integer type {ctype!r}")
            elif (
                financial_table_re.search(tbl)
                and monetary_name_re.search(cname)
                and not non_monetary_allow_re.search(cname)
                and any(ft in ctype for ft in float_types)
            ):
                violations.append(f"{tbl}.{cname} uses floating-point type {ctype!r} for monetary field")

    assert not violations, f"Monetary column integer-only violations in specs/schema.sql: {violations}"


def test_schema_sql_audit_log_append_only_triggers(
    sqlite_mem_db: sqlite3.Connection, e2e: Any
) -> None:
    audit_tbl = e2e.find_table(sqlite_mem_db, ["audit_events", "audit_log", "audit_logs"], [r"audit"])
    assert audit_tbl is not None, "Audit log table not found in specs/schema.sql"

    triggers = e2e.table_triggers(sqlite_mem_db, audit_tbl)
    trig_sql = "\n".join(t["sql"] for t in triggers)
    assert re.search(r"\bBEFORE\s+UPDATE\b", trig_sql, re.IGNORECASE) and re.search(
        r"\bRAISE\s*\(\s*(ABORT|FAIL|ROLLBACK)", trig_sql, re.IGNORECASE
    ), f"Audit table {audit_tbl} missing BEFORE UPDATE RAISE(...) trigger"
    assert re.search(r"\bBEFORE\s+DELETE\b", trig_sql, re.IGNORECASE) and re.search(
        r"\bRAISE\s*\(\s*(ABORT|FAIL|ROLLBACK)", trig_sql, re.IGNORECASE
    ), f"Audit table {audit_tbl} missing BEFORE DELETE RAISE(...) trigger"

    # Live smoke check: insert row, confirm self-assignment UPDATE & DELETE fail via BEFORE triggers
    pk = e2e.insert_minimal_row(sqlite_mem_db, audit_tbl)
    cols = e2e.table_columns(sqlite_mem_db, audit_tbl)
    pk_col = next((c["name"] for c in cols if c["pk"] == 1), "rowid")
    mutable_col = next((c["name"] for c in cols if c["pk"] == 0), pk_col)

    with pytest.raises(sqlite3.Error) as exc_upd:
        sqlite_mem_db.execute(
            f'UPDATE "{audit_tbl}" SET "{mutable_col}" = "{mutable_col}" WHERE "{pk_col}" = ?',
            (pk,),
        )
    assert "foreign key" not in str(exc_upd.value).lower(), (
        f"Audit UPDATE failed due to FK constraint instead of BEFORE UPDATE trigger: {exc_upd.value}"
    )
    with pytest.raises(sqlite3.Error):
        sqlite_mem_db.execute(f'DELETE FROM "{audit_tbl}" WHERE "{pk_col}" = ?', (pk,))


# ---------------------------------------------------------------------------
# Group 1.9 — specs/openapi.yaml (OpenAPI 3.1.0 Validity, $refs & Domains)
# ---------------------------------------------------------------------------


def test_openapi_version_info_and_paths(openapi_spec: dict[str, Any], e2e: Any) -> None:
    version = str(openapi_spec.get("openapi", ""))
    assert version.startswith("3.1."), f"Expected OpenAPI 3.1.x, got {version!r}"

    info = openapi_spec.get("info")
    assert isinstance(info, dict), "openapi.yaml must declare top-level info object"
    assert isinstance(info.get("title"), str) and info["title"].strip()
    assert isinstance(info.get("version"), str) and info["version"].strip()

    paths = openapi_spec.get("paths")
    assert isinstance(paths, dict) and len(paths) >= 10, (
        f"openapi.yaml must declare >= 10 API paths, found {len(paths) if isinstance(paths, dict) else 0}"
    )

    http_methods = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
    for path_key, path_item in paths.items():
        assert isinstance(path_key, str) and path_key.startswith("/"), (
            f"OpenAPI path key must start with '/': {path_key!r}"
        )
        assert isinstance(path_item, dict), f"OpenAPI path item must be dict: {path_key}"
        resolved_item: dict[str, Any] = {}
        if "$ref" in path_item and isinstance(path_item["$ref"], str) and path_item["$ref"].startswith("#"):
            target_item = e2e.resolve_json_pointer(openapi_spec, path_item["$ref"])
            assert isinstance(target_item, dict), f"Path item $ref {path_item['$ref']} did not resolve to dict"
            resolved_item.update(target_item)
        resolved_item.update({k: v for k, v in path_item.items() if k != "$ref"})

        ops = {m: op for m, op in resolved_item.items() if m.lower() in http_methods}
        assert ops, f"OpenAPI path {path_key} defines zero HTTP operations"
        for method, op in ops.items():
            assert isinstance(op, dict) and isinstance(op.get("responses"), dict) and op["responses"], (
                f"OpenAPI operation {method.upper()} {path_key} missing non-empty responses"
            )


def test_openapi_all_internal_refs_resolve(
    openapi_spec: dict[str, Any], specs_dir: Path, workspace_root: Path, e2e: Any
) -> None:
    refs = e2e.collect_all_refs(openapi_spec)
    assert refs, "Expected OpenAPI spec to use reusable $ref components"
    ws_resolved = workspace_root.resolve()
    broken: list[str] = []
    for ref in refs:
        if ref.startswith("#"):
            try:
                e2e.resolve_json_pointer(openapi_spec, ref)
            except (KeyError, IndexError, ValueError) as exc:
                broken.append(f"{ref} ({exc})")
        elif not re.match(r"^https?://", ref, re.IGNORECASE):
            file_part, _, frag = ref.partition("#")
            if not file_part:
                broken.append(f"{ref} (empty relative file path)")
                continue
            target = (specs_dir / file_part).resolve()
            try:
                target.relative_to(ws_resolved)
            except ValueError:
                broken.append(f"{ref} (escapes workspace root)")
                continue
            if not target.is_file():
                broken.append(f"{ref} (file not found: {target})")
                continue
            if frag.startswith("/"):
                try:
                    ext_doc = (
                        e2e.load_json(target)
                        if target.suffix.lower() == ".json"
                        else e2e.load_yaml(target)
                    )
                    if isinstance(ext_doc, dict):
                        e2e.resolve_json_pointer(ext_doc, f"#{frag}")
                except Exception as exc:
                    broken.append(f"{ref} (fragment error: {exc})")
    assert not broken, f"Broken $ref pointers in specs/openapi.yaml: {broken}"


def test_openapi_health_endpoints_and_required_domains(openapi_spec: dict[str, Any], e2e: Any) -> None:
    effective_paths = e2e.get_effective_openapi_paths(openapi_spec)
    joined = "\n".join(sorted(effective_paths))

    assert "/api/v1/health" in effective_paths, (
        f"specs/openapi.yaml must expose /api/v1/health. Found paths: {sorted(effective_paths)[:20]}"
    )
    assert "/api/health" in effective_paths or "/api/health" in str(openapi_spec), (
        "specs/openapi.yaml must document /api/health watchdog alias"
    )

    domain_checks = {
        "auth_or_residents": r"(auth|resident|member|user)",
        "email_ingestion": r"(email|mailbox|ingest)",
        "bills": r"bill",
        "ledger_or_settlements": r"(ledger|journal|balance|split|settlement)",
        "banking_and_webhooks": r"(bank|transaction|webhook|reconcil)",
        "chores": r"chore",
        "consumables": r"consumable",
        "maintenance": r"maintenance",
        "polls_or_notices": r"(poll|notice)",
        "audit": r"audit",
    }
    missing_domains = [
        name for name, pat in domain_checks.items() if not re.search(pat, joined, re.IGNORECASE)
    ]
    assert not missing_domains, (
        f"specs/openapi.yaml missing required API path domains: {missing_domains}. Effective paths: {sorted(effective_paths)}"
    )


def test_openapi_security_schemes_dual_auth(
    openapi_spec: dict[str, Any], specs_dir: Path, workspace_root: Path, e2e: Any
) -> None:
    components = openapi_spec.get("components") or {}
    schemes = components.get("securitySchemes") or {}
    assert isinstance(schemes, dict) and len(schemes) >= 2, (
        f"openapi.yaml must define >= 2 securitySchemes (Ingress + External Portal), got {list(schemes.keys())}"
    )

    ingress_schemes: list[str] = []
    portal_schemes: list[str] = []
    forbidden_uname_schemes: list[str] = []

    for scheme_key, raw_scheme in schemes.items():
        scheme = (
            e2e.resolve_schema_node(
                openapi_spec, raw_scheme, base_dir=specs_dir, workspace_root=workspace_root
            )
            if isinstance(raw_scheme, dict)
            else {}
        )
        stype = scheme.get("type")
        if (
            stype == "apiKey"
            and str(scheme.get("name", "")).strip().lower() == "x-remote-user-name"
        ):
            forbidden_uname_schemes.append(scheme_key)
            continue

        if (
            stype == "apiKey"
            and str(scheme.get("in", "")).lower() == "header"
            and str(scheme.get("name", "")).strip().lower() == "x-remote-user-id"
        ):
            ingress_schemes.append(scheme_key)
            continue

        # External portal scheme must be a distinct, valid non-empty OpenAPI 3.1 securityScheme
        if stype == "http" and isinstance(scheme.get("scheme"), str) and scheme["scheme"].strip():
            portal_schemes.append(scheme_key)
        elif (
            stype == "apiKey"
            and str(scheme.get("in", "")).lower() in {"header", "query", "cookie"}
            and isinstance(scheme.get("name"), str)
            and scheme["name"].strip()
            and not scheme["name"].strip().lower().startswith("x-remote-user")
        ):
            portal_schemes.append(scheme_key)
        elif stype == "oauth2" and isinstance(scheme.get("flows"), dict) and scheme["flows"]:
            portal_schemes.append(scheme_key)
        elif (
            stype == "openIdConnect"
            and isinstance(scheme.get("openIdConnectUrl"), str)
            and scheme["openIdConnectUrl"].strip()
        ):
            portal_schemes.append(scheme_key)
        elif stype == "mutualTLS":
            portal_schemes.append(scheme_key)

    assert not forbidden_uname_schemes, (
        f"openapi.yaml securitySchemes must NEVER declare X-Remote-User-Name for authentication "
        f"(Contract #1 violation): {forbidden_uname_schemes}"
    )
    assert ingress_schemes, (
        "openapi.yaml securitySchemes must declare an Ingress apiKey header scheme named X-Remote-User-Id"
    )
    assert portal_schemes, (
        f"openapi.yaml securitySchemes must also declare a valid non-empty external portal scheme "
        f"(distinct from X-Remote-User-*); found schemes: {schemes!r}"
    )


def test_openapi_monetary_cents_fields_strictly_integer(
    openapi_spec: dict[str, Any], specs_dir: Path, workspace_root: Path, e2e: Any
) -> None:
    components = openapi_spec.get("components") or {}
    schemas = components.get("schemas") or {}
    assert isinstance(schemas, dict) and schemas, "openapi.yaml must declare components.schemas"

    violations: list[str] = []
    checked_count = 0

    def _is_strict_int_types(t: set[str]) -> bool:
        return "integer" in t and t <= {"integer", "null"}

    def _check_monetary_schema(prop_node: Any, sub_path: str) -> None:
        nonlocal checked_count
        checked_count += 1
        types = e2e.extract_schema_types(
            openapi_spec, prop_node, base_dir=specs_dir, workspace_root=workspace_root
        )
        resolved_doc, resolved, resolved_base_dir = e2e.resolve_schema_node_with_context(
            openapi_spec, prop_node, base_dir=specs_dir, workspace_root=workspace_root
        )

        # Allow arrays of strict integers (e.g., installments_cents: int64[])
        if "array" in types and types <= {"array", "null"} and isinstance(resolved.get("items"), dict):
            item_types = e2e.extract_schema_types(
                resolved_doc,
                resolved["items"],
                base_dir=resolved_base_dir,
                workspace_root=workspace_root,
            )
            if not _is_strict_int_types(item_types):
                violations.append(
                    f"{sub_path}.items: expected strictly integer array elements (no float/string), got types={sorted(item_types)}"
                )
            return

        # Allow object maps with strictly integer additionalProperties (e.g., resident_shares_cents: dict[str, int64])
        if (
            "object" in types
            and types <= {"object", "null"}
            and isinstance(resolved.get("additionalProperties"), dict)
        ):
            val_types = e2e.extract_schema_types(
                resolved_doc,
                resolved["additionalProperties"],
                base_dir=resolved_base_dir,
                workspace_root=workspace_root,
            )
            if not _is_strict_int_types(val_types):
                violations.append(
                    f"{sub_path}.additionalProperties: expected strictly integer map values (no float/string), got types={sorted(val_types)}"
                )
            return

        if not _is_strict_int_types(types):
            violations.append(
                f"{sub_path}: expected strictly integer (optionally nullable), got types={sorted(types)}"
            )

    def _walk_schema(node: Any, path: str, depth: int = 0) -> None:
        if not isinstance(node, dict) or depth > 12:
            return
        props = node.get("properties")
        if isinstance(props, dict):
            for prop_name, prop_node in props.items():
                pstr = str(prop_name)
                sub_path = f"{path}.{pstr}"
                if pstr.lower().endswith(("_cents", "_micro_units")):
                    _check_monetary_schema(prop_node, sub_path)
                _walk_schema(prop_node, sub_path, depth + 1)
        for key in ("allOf", "anyOf", "oneOf"):
            branches = node.get(key)
            if isinstance(branches, list):
                for idx, sub in enumerate(branches):
                    _walk_schema(sub, f"{path}.{key}[{idx}]", depth + 1)
        if isinstance(node.get("items"), dict):
            _walk_schema(node["items"], f"{path}.items", depth + 1)
        if isinstance(node.get("additionalProperties"), dict):
            _walk_schema(node["additionalProperties"], f"{path}.additionalProperties", depth + 1)
        for defs_key in ("$defs", "definitions"):
            defs = node.get(defs_key)
            if isinstance(defs, dict):
                for dname, dnode in defs.items():
                    _walk_schema(dnode, f"{path}.{defs_key}.{dname}", depth + 1)

    def _walk_openapi_container(obj: Any, path: str, depth: int = 0) -> None:
        if depth > 14:
            return
        if isinstance(obj, dict):
            if isinstance(obj.get("schema"), dict):
                param_name = obj.get("name")
                if isinstance(param_name, str) and param_name.lower().endswith(
                    ("_cents", "_micro_units")
                ):
                    _check_monetary_schema(obj["schema"], f"{path}.param({param_name})")
                _walk_schema(obj["schema"], f"{path}.schema")
            for k, v in obj.items():
                if k == "schema":
                    continue
                _walk_openapi_container(v, f"{path}.{k}", depth + 1)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                _walk_openapi_container(item, f"{path}[{idx}]", depth + 1)

    for schema_name, schema_node in schemas.items():
        _walk_schema(schema_node, f"components.schemas.{schema_name}")

    # Also traverse inline schemas across paths, webhooks, and reusable requestBodies/responses/parameters/headers/pathItems
    _walk_openapi_container(openapi_spec.get("paths") or {}, "paths")
    _walk_openapi_container(openapi_spec.get("webhooks") or {}, "webhooks")
    for comp_key in ("requestBodies", "responses", "parameters", "headers", "pathItems"):
        _walk_openapi_container(components.get(comp_key) or {}, f"components.{comp_key}")

    assert checked_count >= 1, (
        "openapi.yaml must declare integer *_cents monetary properties per Contract #4"
    )
    assert not violations, (
        f"Floating-point or non-integer monetary fields found in specs/openapi.yaml:\n"
        + "\n".join(violations)
    )
