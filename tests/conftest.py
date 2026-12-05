"""Shared pytest fixtures, runtime bridges, and opaque-box helpers for ShareHouse E2E tests.

Derived strictly from ORIGINAL_REQUEST.md and PROJECT.md (Interface Contracts #1-#6
and Feature Inventory F01-F27). Supports workspace root override via:
  1. --workspace-root CLI option
  2. SHAREHOUSE_WORKSPACE environment variable
  3. SHAREHOUSE_WORKSPACE_ROOT environment variable
  4. Default: /home/antigravity

Zero-install runtime dependency bridge:
  - YAML: native PyYAML -> /usr/bin/python3 (PyYAML 6.0.1) -> check-jsonschema venv (ruamel.yaml)
  - JSON Schema Draft 2020-12: native jsonschema -> /opt/pipx/venvs/check-jsonschema/bin/python
    (always augmented with a strict RFC 3339 date-time FormatChecker requiring 'T' and timezone).
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import urllib.parse
import uuid
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, Sequence

import pytest

# ---------------------------------------------------------------------------
# Canonical Project Constants (Single Source of Truth from PROJECT.md)
# ---------------------------------------------------------------------------

DEFAULT_WORKSPACE = Path("/home/antigravity")

REQUIRED_DOCS: tuple[str, ...] = (
    "docs/01-research-and-product-vision.md",
    "docs/02-user-personas-ux-and-governance.md",
    "docs/03-ha-addon-platform-architecture.md",
    "docs/04-security-privacy-and-auth.md",
    "docs/05-email-ingestion-and-bill-parsing.md",
    "docs/06-financial-ledger-and-splitting-engine.md",
    "docs/07-australian-banking-and-reconciliation.md",
    "docs/08-data-model-and-api-contracts.md",
    "docs/09-implementation-roadmap-and-testing-plan.md",
)

RESEARCH_DOCS: tuple[str, ...] = REQUIRED_DOCS[:7]

REQUIRED_SPECS: tuple[str, ...] = (
    "specs/config.yaml",
    "specs/apparmor.txt",
    "specs/repository.yaml",
    "specs/bill-extraction.schema.json",
    "specs/vendor-template-example.yaml",
    "specs/bank-transaction-event.schema.json",
    "specs/schema.sql",
    "specs/openapi.yaml",
)

REQUIRED_DELIVERABLES: tuple[str, ...] = ("README.md", *REQUIRED_DOCS, *REQUIRED_SPECS)

REQUIRED_ARCHS: frozenset[str] = frozenset({"aarch64", "amd64"})
FORBIDDEN_ARCHS: frozenset[str] = frozenset({"armv7", "armhf", "i386"})

RBAC_ROLES: frozenset[str] = frozenset({"admin", "member", "guest", "former_tenant"})

BILL_REQUIRED_FIELDS: tuple[str, ...] = (
    "schema_version",
    "vendor_name",
    "category",
    "currency",
    "issue_date",
    "due_date",
    "period_start",
    "period_end",
    "new_charges_cents",
    "previous_balance_cents",
    "payments_received_cents",
    "adjustments_credits_cents",
    "tax_cents",
    "total_amount_due_cents",
    "meter_read_type",
    "payment_method",
    "extraction_tier",
    "confidence_score",
    "validation_status",
    "payment_refs",
    "utility_identifiers",
    "usage",
)

BILL_MONETARY_FIELDS: tuple[str, ...] = (
    "new_charges_cents",
    "previous_balance_cents",
    "payments_received_cents",
    "adjustments_credits_cents",
    "tax_cents",
    "total_amount_due_cents",
)

BILL_CATEGORIES: frozenset[str] = frozenset(
    {
        "electricity",
        "gas",
        "water",
        "internet",
        "rent",
        "council_rates",
        "insurance",
        "streaming",
        "consumables",
        "other",
    }
)
METER_READ_TYPES: frozenset[str] = frozenset({"actual", "estimated", "not_applicable"})
PAYMENT_METHODS: frozenset[str] = frozenset({"manual", "autopay", "direct_debit", "payto"})
EXTRACTION_TIERS: frozenset[str] = frozenset(
    {"template", "qr_deterministic", "local_llm", "cloud_llm", "manual"}
)
VALIDATION_STATUSES: frozenset[str] = frozenset({"PASS", "WARN", "FAIL"})
BPAY_CRN_TYPES: frozenset[str] = frozenset({"fixed", "variable"})
USAGE_UNITS: frozenset[str] = frozenset({"kWh", "MJ", "kL", "L", "GB"})

BANK_REQUIRED_FIELDS: tuple[str, ...] = (
    "schema_version",
    "event_id",
    "external_tx_id",
    "dedup_hash",
    "source_adapter",
    "trust_level",
    "status",
    "account_id",
    "direction",
    "amount_cents",
    "currency",
    "occurred_at",
    "settled_at",
    "running_balance_cents",
    "counterparty_name",
    "description",
    "payment_rail",
    "bpay_biller_code",
    "bpay_crn",
    "osko_reference",
    "visibility_scope",
)

BANK_SOURCE_ADAPTERS: frozenset[str] = frozenset(
    {
        "up_api",
        "banksync",
        "redbark",
        "pocketsmith",
        "simplefin",
        "ofx_import",
        "csv_import",
        "pdf_import",
        "email_alert",
        "android_notification",
        "ios_shortcut",
    }
)
BANK_TRUST_LEVELS: frozenset[str] = frozenset(
    {
        "authoritative_api",
        "authoritative_file",
        "verified_dkim_email",
        "tentative_push",
        "unverified_quarantine",
    }
)
BANK_TX_STATUSES: frozenset[str] = frozenset(
    {"HELD", "PENDING_TENTATIVE", "SETTLED", "DELETED"}
)
BANK_DIRECTIONS: frozenset[str] = frozenset({"credit", "debit"})
PAYMENT_RAILS: frozenset[str] = frozenset(
    {
        "npp_osko",
        "payid",
        "bpay",
        "becs_direct_debit",
        "payto",
        "card",
        "internal",
        "unknown",
    }
)
VISIBILITY_SCOPES: frozenset[str] = frozenset({"PRIVATE_QUARANTINE", "SHARED_HOUSE"})

VACANCY_POLICIES: frozenset[str] = frozenset(
    {"absorb_by_active", "charge_house_fund", "charge_landlord"}
)

CUSTOM_HA_EVENTS: tuple[str, ...] = (
    "sharehouse_bill_received",
    "sharehouse_bill_needs_review",
    "sharehouse_bill_approved",
    "sharehouse_bill_due",
    "sharehouse_payment_matched",
    "sharehouse_payment_confirmed",
    "sharehouse_chore_due",
    "sharehouse_chore_completed",
    "sharehouse_cdr_consent_expiring",
    "sharehouse_arrears_detected",
)

PROHIBITED_BANK_ADAPTERS: frozenset[str] = frozenset(
    {"plaid", "gocardless", "akahu", "buxfer", "frollo", "screen_scrape", "screen_scraper"}
)

PLACEHOLDER_HOSTS: frozenset[str] = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "placeholder.com",
        "your-domain.com",
        "yourdomain.com",
        "foo.bar",
        "localhost",
        "127.0.0.1",
        "homeassistant.local",
    }
)

# Pre-installed runtime interpreter paths for zero-install bridge
_SYSTEM_PYYAML_PYTHON = "/usr/bin/python3"
_JSONSCHEMA_VENV_PYTHON = "/opt/pipx/venvs/check-jsonschema/bin/python"

# ---------------------------------------------------------------------------
# Pytest Hooks (CLI Option + Custom Markers)
# ---------------------------------------------------------------------------


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--workspace-root",
        action="store",
        default=None,
        help="Override target ShareHouse workspace root directory (default: /home/antigravity).",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "tier1: Tier 1 deliverables, syntax, and schema validity tests")
    config.addinivalue_line("markers", "tier2: Tier 2 boundary, constraint, and invariant tests")
    config.addinivalue_line("markers", "tier3: Tier 3 cross-document contracts and link integrity tests")
    config.addinivalue_line("markers", "tier4: Tier 4 end-to-end AU share-house scenarios and traceability")
    config.addinivalue_line("markers", "tier5: Tier 5 white-box adversarial hardening and competitive-superiority tests")


# ---------------------------------------------------------------------------
# Zero-Install Runtime Bridges: YAML & JSON Schema Draft 2020-12
# ---------------------------------------------------------------------------

_YAML_SUBPROCESS_SCRIPT = r"""
import datetime, json, sys

text = sys.stdin.read()
try:
    import yaml
    data = yaml.safe_load(text)
except ImportError:
    from ruamel.yaml import YAML
    y = YAML(typ="safe")
    data = y.load(text)

def _convert(obj):
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): _convert(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_convert(v) for v in obj]
    return obj

sys.stdout.write(json.dumps(_convert(data), allow_nan=False))
"""


def _convert_yaml_dates(obj: Any) -> Any:
    """Convert YAML-parsed date/datetime objects to ISO strings while strictly preserving scalar types."""
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): _convert_yaml_dates(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_convert_yaml_dates(v) for v in obj]
    return obj


def load_yaml_text(text: str, source_label: str = "<string>") -> Any:
    """Parse YAML using native PyYAML or pre-installed interpreter bridge, preserving exact types."""
    try:
        import yaml  # type: ignore[import-not-found]

        return _convert_yaml_dates(yaml.safe_load(text))
    except ImportError:
        pass
    except Exception as exc:
        raise ValueError(f"YAML parse error in {source_label}: {exc}") from exc

    last_err = ""
    for interpreter in (_SYSTEM_PYYAML_PYTHON, _JSONSCHEMA_VENV_PYTHON):
        if not Path(interpreter).exists():
            continue
        proc = subprocess.run(
            [interpreter, "-c", _YAML_SUBPROCESS_SCRIPT],
            input=text,
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )
        if proc.returncode == 0:
            return json.loads(proc.stdout)
        last_err = proc.stderr.strip() or proc.stdout.strip()
        if "ImportError" not in last_err and "ModuleNotFoundError" not in last_err:
            raise ValueError(f"YAML parse error in {source_label}: {last_err}")

    raise RuntimeError(
        f"No YAML parser available to parse {source_label}. Last error: {last_err}"
    )


def load_yaml(path: Path) -> Any:
    assert path.exists(), f"Required YAML file does not exist: {path}"
    return load_yaml_text(path.read_text(encoding="utf-8"), source_label=str(path))


def load_json(path: Path) -> Any:
    assert path.exists(), f"Required JSON file does not exist: {path}"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON parse error in {path}: {exc}") from exc


_JSONSCHEMA_SUBPROCESS_SCRIPT = r"""
import datetime, json, sys, uuid
from jsonschema import Draft202012Validator, FormatChecker, SchemaError

def _build_format_checker():
    fc = FormatChecker()

    @fc.checks("date-time", ValueError)
    def _check_datetime(val):
        if not isinstance(val, str):
            return True
        if "T" not in val and "t" not in val:
            raise ValueError("Missing 'T' separator in RFC 3339 date-time")
        dt = datetime.datetime.fromisoformat(val)
        if dt.tzinfo is None:
            raise ValueError("Missing timezone offset in RFC 3339 date-time")
        return True

    @fc.checks("date", ValueError)
    def _check_date(val):
        if not isinstance(val, str):
            return True
        if len(val) != 10 or val[4] != "-" or val[7] != "-":
            raise ValueError("Date must be YYYY-MM-DD")
        datetime.date.fromisoformat(val)
        return True

    @fc.checks("uuid", ValueError)
    def _check_uuid(val):
        if not isinstance(val, str):
            return True
        uuid.UUID(val)
        return True

    return fc

req = json.loads(sys.stdin.read())
mode = req["mode"]
schema = req["schema"]

if mode == "check_schema":
    try:
        Draft202012Validator.check_schema(schema)
        out = {"errors": []}
    except SchemaError as exc:
        out = {"errors": [str(exc)]}
elif mode == "validate_batch":
    fc = _build_format_checker()
    validator = Draft202012Validator(schema, format_checker=fc)
    results = []
    for inst in req["instances"]:
        errs = []
        for e in sorted(validator.iter_errors(inst), key=lambda x: [str(p) for p in x.absolute_path]):
            loc = ".".join(str(p) for p in e.absolute_path) or "<root>"
            errs.append(f"{loc}: {e.message}")
        results.append(errs)
    out = {"results": results}
else:
    raise ValueError(f"Unknown mode: {mode}")

sys.stdout.write(json.dumps(out))
"""


def _build_native_format_checker(jsonschema_mod: Any) -> Any:
    fc = jsonschema_mod.FormatChecker()

    @fc.checks("date-time", ValueError)
    def _check_datetime(val: object) -> bool:
        if not isinstance(val, str):
            return True
        if "T" not in val and "t" not in val:
            raise ValueError("Missing 'T' separator in RFC 3339 date-time")
        dt = datetime.datetime.fromisoformat(val)
        if dt.tzinfo is None:
            raise ValueError("Missing timezone offset in RFC 3339 date-time")
        return True

    @fc.checks("date", ValueError)
    def _check_date(val: object) -> bool:
        if not isinstance(val, str):
            return True
        if len(val) != 10 or val[4] != "-" or val[7] != "-":
            raise ValueError("Date must be YYYY-MM-DD")
        datetime.date.fromisoformat(val)
        return True

    @fc.checks("uuid", ValueError)
    def _check_uuid(val: object) -> bool:
        if not isinstance(val, str):
            return True
        uuid.UUID(val)
        return True

    return fc


def check_meta_schema_2020_12(schema: dict[str, Any]) -> list[str]:
    """Validate that `schema` is a valid JSON Schema Draft 2020-12 document."""
    try:
        import jsonschema  # type: ignore[import-not-found]

        try:
            jsonschema.Draft202012Validator.check_schema(schema)
            return []
        except jsonschema.SchemaError as exc:
            return [str(exc)]
    except ImportError:
        pass

    assert Path(_JSONSCHEMA_VENV_PYTHON).exists(), (
        f"jsonschema runtime not found natively or at {_JSONSCHEMA_VENV_PYTHON}"
    )
    proc = subprocess.run(
        [_JSONSCHEMA_VENV_PYTHON, "-c", _JSONSCHEMA_SUBPROCESS_SCRIPT],
        input=json.dumps({"mode": "check_schema", "schema": schema}),
        text=True,
        capture_output=True,
        timeout=25,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"jsonschema subprocess failed: {proc.stderr}")
    return json.loads(proc.stdout)["errors"]


def validate_json_schema_batch(
    instances: Sequence[Any], schema: dict[str, Any]
) -> list[list[str]]:
    """Validate a batch of instances against a Draft 2020-12 JSON Schema with strict format checking."""
    try:
        import jsonschema  # type: ignore[import-not-found]

        fc = _build_native_format_checker(jsonschema)
        validator = jsonschema.Draft202012Validator(schema, format_checker=fc)
        results: list[list[str]] = []
        for inst in instances:
            errs = [
                f"{'.'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}"
                for e in sorted(validator.iter_errors(inst), key=lambda x: [str(p) for p in x.absolute_path])
            ]
            results.append(errs)
        return results
    except ImportError:
        pass

    assert Path(_JSONSCHEMA_VENV_PYTHON).exists(), (
        f"jsonschema runtime not found natively or at {_JSONSCHEMA_VENV_PYTHON}"
    )
    proc = subprocess.run(
        [_JSONSCHEMA_VENV_PYTHON, "-c", _JSONSCHEMA_SUBPROCESS_SCRIPT],
        input=json.dumps(
            {"mode": "validate_batch", "schema": schema, "instances": list(instances)}
        ),
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"jsonschema subprocess failed: {proc.stderr}")
    return json.loads(proc.stdout)["results"]


def validate_json_schema(instance: Any, schema: dict[str, Any]) -> list[str]:
    """Validate a single JSON instance against a Draft 2020-12 JSON Schema."""
    return validate_json_schema_batch([instance], schema)[0]


# ---------------------------------------------------------------------------
# JSON Pointer, JSON Schema Introspection, HA Config & OpenAPI Helpers
# ---------------------------------------------------------------------------


def resolve_json_pointer(doc: Any, ref: str) -> Any:
    """Resolve an internal RFC 6901 JSON Pointer (`#/...`) inside `doc`."""
    if not isinstance(ref, str) or not ref.startswith("#"):
        raise KeyError(f"Not an internal JSON pointer: {ref!r}")
    if ref in ("#", "#/"):
        return doc
    parts = ref[2:].split("/")
    cur = doc
    for raw_part in parts:
        part = urllib.parse.unquote(raw_part).replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict):
            if part not in cur:
                raise KeyError(f"JSON pointer {ref!r} missing key {part!r}")
            cur = cur[part]
        elif isinstance(cur, list):
            idx = int(part)
            cur = cur[idx]
        else:
            raise KeyError(f"JSON pointer {ref!r} cannot traverse scalar at {part!r}")
    return cur


def collect_all_refs(obj: Any) -> list[str]:
    """Recursively collect every `$ref` string in an OpenAPI or JSON Schema document."""
    refs: list[str] = []
    if isinstance(obj, dict):
        if "$ref" in obj and isinstance(obj["$ref"], str):
            refs.append(obj["$ref"])
        for val in obj.values():
            refs.extend(collect_all_refs(val))
    elif isinstance(obj, list):
        for item in obj:
            refs.extend(collect_all_refs(item))
    return refs


_EXTERNAL_DOC_CACHE: dict[tuple[str, int, int], Any] = {}


def _load_external_ref(
    ref: str,
    base_dir: Path | None,
    workspace_root: Path | None,
) -> tuple[dict[str, Any], Any, Path] | None:
    """Resolve a workspace-contained relative non-HTTP `$ref` (e.g. `./foo.json#/properties/x`)."""
    if (
        base_dir is None
        or not isinstance(ref, str)
        or ref.startswith("#")
        or re.match(r"^https?://", ref, re.IGNORECASE)
    ):
        return None
    file_part, _, frag = ref.partition("#")
    if not file_part:
        return None
    try:
        target_path = (base_dir / file_part).resolve()
        if workspace_root is not None:
            target_path.relative_to(workspace_root.resolve())
        if not target_path.is_file():
            return None
        st = target_path.stat()
        cache_key = (str(target_path), st.st_mtime_ns, st.st_size)
        if cache_key in _EXTERNAL_DOC_CACHE:
            ext_doc = _EXTERNAL_DOC_CACHE[cache_key]
        else:
            ext_doc = (
                load_json(target_path)
                if target_path.suffix.lower() == ".json"
                else load_yaml(target_path)
            )
            _EXTERNAL_DOC_CACHE[cache_key] = ext_doc
        if not isinstance(ext_doc, dict):
            return None
        target_node = resolve_json_pointer(ext_doc, f"#{frag}") if frag else ext_doc
        return ext_doc, target_node, target_path.parent
    except Exception:
        return None


def resolve_schema_node_with_context(
    root_schema: dict[str, Any],
    node: Any,
    _depth: int = 0,
    *,
    base_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any], Path | None]:
    """Like `resolve_schema_node`, also returning `(resolved_doc, resolved_node, resolved_base_dir)`."""
    if not isinstance(node, dict) or _depth > 10:
        return root_schema, {}, base_dir
    merged: dict[str, Any] = {}
    merged_props: dict[str, Any] = {}
    ctx_doc = root_schema
    ctx_base = base_dir

    def _merge_dict(src: dict[str, Any]) -> None:
        if isinstance(src.get("properties"), dict):
            merged_props.update(src["properties"])
        merged.update(src)

    if "$ref" in node and isinstance(node["$ref"], str):
        ref_str = node["$ref"]
        if ref_str.startswith("#"):
            target = resolve_json_pointer(root_schema, ref_str)
            ref_doc, ref_node, ref_base = resolve_schema_node_with_context(
                root_schema,
                target,
                _depth + 1,
                base_dir=base_dir,
                workspace_root=workspace_root,
            )
            _merge_dict(ref_node)
            ctx_doc, ctx_base = ref_doc, ref_base
        else:
            ext = _load_external_ref(ref_str, base_dir, workspace_root)
            if ext is not None:
                ext_doc, ext_target, ext_base = ext
                ref_doc, ref_node, ref_base = resolve_schema_node_with_context(
                    ext_doc,
                    ext_target,
                    _depth + 1,
                    base_dir=ext_base,
                    workspace_root=workspace_root,
                )
                _merge_dict(ref_node)
                ctx_doc, ctx_base = ref_doc, ref_base
    if isinstance(node.get("allOf"), list):
        for sub in node["allOf"]:
            sub_doc, sub_node, sub_base = resolve_schema_node_with_context(
                root_schema,
                sub,
                _depth + 1,
                base_dir=base_dir,
                workspace_root=workspace_root,
            )
            _merge_dict(sub_node)
            if "items" in sub_node or "additionalProperties" in sub_node:
                ctx_doc, ctx_base = sub_doc, sub_base
    for branch_key in ("anyOf", "oneOf"):
        if isinstance(node.get(branch_key), list):
            non_null = [
                sub
                for sub in node[branch_key]
                if not (
                    isinstance(sub, dict)
                    and (
                        sub.get("type") == "null"
                        or (
                            "$ref" in sub
                            and resolve_schema_node_with_context(
                                root_schema,
                                sub,
                                _depth + 1,
                                base_dir=base_dir,
                                workspace_root=workspace_root,
                            )[1].get("type")
                            == "null"
                        )
                    )
                )
            ]
            if len(non_null) == 1:
                sub_doc, sub_node, sub_base = resolve_schema_node_with_context(
                    root_schema,
                    non_null[0],
                    _depth + 1,
                    base_dir=base_dir,
                    workspace_root=workspace_root,
                )
                _merge_dict(sub_node)
                if "items" in sub_node or "additionalProperties" in sub_node:
                    ctx_doc, ctx_base = sub_doc, sub_base
    for k, v in node.items():
        if k != "$ref":
            if k == "properties" and isinstance(v, dict):
                merged_props.update(v)
            else:
                merged[k] = v
            if k in ("items", "additionalProperties"):
                ctx_doc, ctx_base = root_schema, base_dir
    if merged_props:
        merged["properties"] = merged_props
    return ctx_doc, merged, ctx_base


def resolve_schema_node(
    root_schema: dict[str, Any],
    node: Any,
    _depth: int = 0,
    *,
    base_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    """Follow internal/relative `$ref`, merge `allOf`, and unwrap single non-null `anyOf`/`oneOf` branches."""
    return resolve_schema_node_with_context(
        root_schema,
        node,
        _depth,
        base_dir=base_dir,
        workspace_root=workspace_root,
    )[1]


def extract_schema_types(
    root_schema: dict[str, Any],
    node: Any,
    _depth: int = 0,
    *,
    base_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> set[str]:
    """Extract all JSON Schema type strings declared on `node`, following internal/relative `$ref`/`anyOf`/`oneOf`/`allOf`."""
    if not isinstance(node, dict) or _depth > 10:
        return set()
    types: set[str] = set()
    raw_type = node.get("type")
    if isinstance(raw_type, str):
        types.add(raw_type)
    elif isinstance(raw_type, list):
        types.update(t for t in raw_type if isinstance(t, str))

    if "$ref" in node and isinstance(node["$ref"], str):
        ref_str = node["$ref"]
        if ref_str.startswith("#"):
            target = resolve_json_pointer(root_schema, ref_str)
            types.update(
                extract_schema_types(
                    root_schema,
                    target,
                    _depth + 1,
                    base_dir=base_dir,
                    workspace_root=workspace_root,
                )
            )
        else:
            ext = _load_external_ref(ref_str, base_dir, workspace_root)
            if ext is not None:
                ext_doc, ext_target, ext_base = ext
                types.update(
                    extract_schema_types(
                        ext_doc,
                        ext_target,
                        _depth + 1,
                        base_dir=ext_base,
                        workspace_root=workspace_root,
                    )
                )

    for branch_key in ("anyOf", "oneOf", "allOf"):
        for sub in node.get(branch_key, []) or []:
            types.update(
                extract_schema_types(
                    root_schema,
                    sub,
                    _depth + 1,
                    base_dir=base_dir,
                    workspace_root=workspace_root,
                )
            )
    return types


def extract_schema_enum(root_schema: dict[str, Any], node: Any, _depth: int = 0) -> set[Any] | None:
    """Extract enum values declared on `node` (following `$ref`/`anyOf`/`oneOf`/`const`)."""
    if not isinstance(node, dict) or _depth > 10:
        return None
    resolved = resolve_schema_node(root_schema, node, _depth + 1)
    if "enum" in resolved and isinstance(resolved["enum"], list):
        return {v for v in resolved["enum"] if v is not None}
    if "const" in resolved and resolved["const"] is not None:
        return {resolved["const"]}
    found: set[Any] = set()
    for branch_key in ("anyOf", "oneOf", "allOf"):
        for sub in resolved.get(branch_key, []) or []:
            sub_enum = extract_schema_enum(root_schema, sub, _depth + 1)
            if sub_enum:
                found.update(sub_enum)
    return found or None


def extract_schema_properties(root_schema: dict[str, Any], node: Any) -> dict[str, Any]:
    """Extract sub-object `properties` following `$ref`/`anyOf`/`oneOf`/`allOf`."""
    resolved = resolve_schema_node(root_schema, node)
    props: dict[str, Any] = {}
    if isinstance(resolved.get("properties"), dict):
        props.update(resolved["properties"])
    for branch_key in ("anyOf", "oneOf", "allOf"):
        for sub in resolved.get(branch_key, []) or []:
            sub_res = resolve_schema_node(root_schema, sub)
            if isinstance(sub_res.get("properties"), dict):
                props.update(sub_res["properties"])
    return props


def resolve_schema_version(schema: dict[str, Any], default: str = "1.0.0") -> str:
    """Pick a valid `schema_version` string honoring any `const` or `enum` in the schema."""
    prop = schema.get("properties", {}).get("schema_version", {})
    resolved = resolve_schema_node(schema, prop)
    if isinstance(resolved.get("const"), str):
        return resolved["const"]
    enum_vals = resolved.get("enum")
    if isinstance(enum_vals, list) and enum_vals and isinstance(enum_vals[0], str):
        return enum_vals[0]
    pattern = resolved.get("pattern")
    if isinstance(pattern, str):
        if re.fullmatch(pattern, default):
            return default
        for candidate in ("1.0.0", "1.0", "v1", "1"):
            if re.fullmatch(pattern, candidate):
                return candidate
    return default


def normalize_ha_map(map_entries: Sequence[Any]) -> dict[str, bool]:
    """Normalize HA App `map:` entries (string or object form) into `{mount_type: read_only}`."""
    result: dict[str, bool] = {}
    for entry in map_entries or []:
        if isinstance(entry, str):
            parts = entry.split(":")
            mtype = parts[0].strip()
            mode = parts[1].strip().lower() if len(parts) > 1 else "ro"
            result[mtype] = mode != "rw"
        elif isinstance(entry, dict):
            mtype = str(entry.get("type", "")).strip()
            if mtype:
                result[mtype] = bool(entry.get("read_only", True))
    return result


def get_effective_openapi_paths(spec: dict[str, Any]) -> set[str]:
    """Return both raw OpenAPI path keys and server-base-joined paths (expanding server variables)."""
    raw_paths = spec.get("paths", {}) or {}
    effective: set[str] = set()
    servers = spec.get("servers", []) or []
    prefixes: list[str] = [""]
    for srv in servers:
        if isinstance(srv, dict) and isinstance(srv.get("url"), str):
            orig_url = srv["url"]
            candidate_urls: list[str] = []

            default_url = orig_url
            variables = srv.get("variables")
            if isinstance(variables, dict):
                for var_name, var_spec in variables.items():
                    if isinstance(var_spec, dict) and "default" in var_spec:
                        default_url = default_url.replace(
                            f"{{{var_name}}}", str(var_spec["default"])
                        )
            candidate_urls.append(default_url)

            # Also evaluate empty-substituted server URL so non-empty {ingress_path} defaults
            # (e.g. "/api/hassio_ingress/example-token") still expose canonical "/api/v1/..." paths
            if "{" in orig_url and "}" in orig_url:
                empty_url = re.sub(r"\{[^}]+\}", "", orig_url)
                if empty_url not in candidate_urls:
                    candidate_urls.append(empty_url)

            for cand_url in candidate_urls:
                norm_url = re.sub(r"^/+", "/", cand_url) if "://" not in cand_url else cand_url
                parsed = urllib.parse.urlparse(norm_url)
                base_path = parsed.path.rstrip("/")
                if base_path and base_path != "/" and base_path not in prefixes:
                    prefixes.append(base_path)
    for path in raw_paths.keys():
        if not isinstance(path, str):
            continue
        effective.add(path)
        for prefix in prefixes:
            if prefix and not path.startswith(prefix):
                joined = f"{prefix}/{path.lstrip('/')}"
                effective.add(joined)
    return effective


# ---------------------------------------------------------------------------
# Markdown Non-Prose Stripping, Relative Link Extraction & Placeholder Scanner
# ---------------------------------------------------------------------------

_FENCE_BACKTICK_OPEN_RE = re.compile(r"^\s*(`{3,})[^`]*$")
_FENCE_TILDE_OPEN_RE = re.compile(r"^\s*(~{3,}).*$")
_INLINE_CODE_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_REF_LINK_DEF_RE = re.compile(
    r"""^\s{0,3}\[(?!\^)([^\]]+)\]:\s*<?([^\s>]+)>?(?:\s+(?:"[^"]*"|'[^']*'|\([^)]*\)))?\s*$"""
)


def strip_fenced_code_blocks(text: str) -> str:
    """Replace CommonMark fenced code block lines with blank lines (preserving line numbers)."""
    out_lines: list[str] = []
    active_char: str | None = None
    active_len = 0
    for line in text.splitlines():
        if active_char is None:
            m = _FENCE_BACKTICK_OPEN_RE.match(line) or _FENCE_TILDE_OPEN_RE.match(line)
            if m:
                fence = m.group(1)
                active_char = fence[0]
                active_len = len(fence)
                out_lines.append("")
            else:
                out_lines.append(line)
        else:
            close_re = re.compile(rf"^\s*{re.escape(active_char)}{{{active_len},}}\s*$")
            if close_re.match(line):
                active_char = None
                active_len = 0
            out_lines.append("")
    return "\n".join(out_lines)


def strip_markdown_non_prose(text: str) -> str:
    """Strip fenced code blocks, HTML comments, and inline code spans while preserving line count."""
    no_fences = strip_fenced_code_blocks(text)

    def _blank_preserving_newlines(match: re.Match[str]) -> str:
        return "\n" * match.group(0).count("\n")

    no_comments = _HTML_COMMENT_RE.sub(_blank_preserving_newlines, no_fences)
    out_lines = [
        _INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), line)
        for line in no_comments.splitlines()
    ]
    return "\n".join(out_lines)


def _extract_inline_link_targets_from_line(line: str) -> list[str]:
    """Parse CommonMark inline `[label](dest "title")` targets supporting balanced parens & `<dest>`."""
    targets: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        bracket_start = line.find("](", i)
        if bracket_start == -1:
            break
        pos = bracket_start + 2
        while pos < n and line[pos].isspace():
            pos += 1
        if pos >= n:
            break
        if line[pos] == "<":
            end_angle = line.find(">", pos + 1)
            if end_angle == -1:
                i = pos + 1
                continue
            dest = line[pos + 1 : end_angle].strip()
            close_paren = line.find(")", end_angle + 1)
            i = (close_paren + 1) if close_paren != -1 else (end_angle + 1)
            targets.append(dest)
        else:
            depth = 0
            start = pos
            while pos < n:
                ch = line[pos]
                if ch == "\\" and pos + 1 < n:
                    pos += 2
                    continue
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    if depth == 0:
                        break
                    depth -= 1
                elif ch.isspace() and depth == 0:
                    break
                pos += 1
            dest = line[start:pos].strip()
            targets.append(dest)
            i = pos + 1
    return targets


def extract_relative_markdown_links(doc_path: Path) -> list[tuple[int, str, str]]:
    """Return `(line_no, raw_target, clean_rel_path)` for all non-external links in a Markdown doc."""
    stripped = strip_markdown_non_prose(doc_path.read_text(encoding="utf-8"))
    results: list[tuple[int, str, str]] = []
    for line_no, line in enumerate(stripped.splitlines(), start=1):
        raw_targets = _extract_inline_link_targets_from_line(line)
        ref_m = _REF_LINK_DEF_RE.match(line)
        if ref_m:
            raw_targets.append(ref_m.group(2))
        for raw in raw_targets:
            target = raw.strip()
            if not target or target.startswith("#"):
                continue
            if target.lower().startswith("file:"):
                results.append((line_no, target, target))
                continue
            if _SCHEME_RE.match(target):
                continue
            clean = urllib.parse.unquote(target.split("#", 1)[0].split("?", 1)[0]).strip()
            if not clean:
                continue
            results.append((line_no, target, clean))
    return results


# Placeholder patterns: strict uppercase TODO (never HA `todo.*`), case-insensitive TBD/FIXME/lorem/[insert ...]
_UPPER_PLACEHOLDER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("TODO", re.compile(r"\bTODO\b")),
)
_CI_PLACEHOLDER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("FIXME", re.compile(r"\bFIXME\b", re.IGNORECASE)),
    ("TBD", re.compile(r"\bTBD\b", re.IGNORECASE)),
    ("lorem ipsum", re.compile(r"\blorem\s+ipsum\b", re.IGNORECASE)),
    ("[insert ...]", re.compile(r"\[\s*insert\b[^\]]*\]", re.IGNORECASE)),
    ("<insert ...>", re.compile(r"<\s*insert\b[^>]*>", re.IGNORECASE)),
    ("<placeholder>", re.compile(r"<\s*placeholder\s*>", re.IGNORECASE)),
)
_META_LINT_CONTEXT_RE = re.compile(
    r"(placeholder|lint|forbid|disallow|reject\w*|marker|hygiene|quality\s+gate|"
    r"zero\s+.*(?:todo|tbd|fixme)|ban\s+.*(?:todo|tbd|fixme)|no\s+.*(?:todo|tbd|fixme)|"
    r"ci\s+check|zero-placeholder|scan\s+for)",
    re.IGNORECASE,
)
_CI_GREP_LINT_LINE_RE = re.compile(
    r"""^\s*(?:\$\s*)?(?:-\s*)?(?:run:\s*['"]?)?(?:if\s+)?(?:!\s*)?"""
    r"""(?:grep|egrep|rg|ripgrep|ag|git\s+grep)\b[^\n#]*"""
    r"""(?:TODO\s*\|\s*(?:TBD|FIXME)|(?:TBD|FIXME)\s*\|\s*TODO)[^\n#]*$""",
    re.IGNORECASE,
)
_SMUGGLED_PLACEHOLDER_TASK_RE = re.compile(r"\b(?:TODO|TBD|FIXME)\s*:", re.IGNORECASE)
_SMUGGLED_NON_TODO_PLACEHOLDER_RE = re.compile(
    r"\[\s*insert\b|<\s*insert\b|<\s*placeholder\s*>",
    re.IGNORECASE,
)
_LOREM_IPSUM_RE = re.compile(r"\blorem\s+ipsum\b", re.IGNORECASE)
_QUOTED_GREP_LOREM_ALT_RE = re.compile(
    r"""(['"])[^'"]*(?:TODO\s*\|\s*(?:TBD|FIXME)|(?:TBD|FIXME)\s*\|\s*TODO)[^'"]*\|\s*lorem\s+ipsum(?:\s*\|[^'"]*|\s*(?:\)|\\b|\$){1,4})?\1"""
    r"""|(['"])[^'"]*\blorem\s+ipsum\s*\|[^'"]*(?:TODO\s*\|\s*(?:TBD|FIXME)|(?:TBD|FIXME)\s*\|\s*TODO)[^'"]*\2""",
    re.IGNORECASE,
)
_META_LITERAL_SPAN_RE = re.compile(
    r"""^\s*(?:"""
    r"""(?:\\b)?\(?\s*(?:TODO|TBD|FIXME)(?:\s*[|,/]\s*(?:TODO|TBD|FIXME))*\s*\)?(?:\\b)?"""
    r"""|lorem\s+ipsum"""
    r"""|\[\s*insert(?:\s+\.\.\.|\s*\.\.\.)?\s*\]?"""
    r"""|<\s*insert(?:\s+\.\.\.|\s*\.\.\.)?\s*>"""
    r"""|<\s*placeholder\s*>"""
    r""")\s*$""",
    re.IGNORECASE,
)


def _is_ci_grep_lint_command(line: str) -> bool:
    if (
        not _CI_GREP_LINT_LINE_RE.match(line)
        or _SMUGGLED_PLACEHOLDER_TASK_RE.search(line)
        or _SMUGGLED_NON_TODO_PLACEHOLDER_RE.search(line)
    ):
        return False
    if _LOREM_IPSUM_RE.search(line):
        stripped = _QUOTED_GREP_LOREM_ALT_RE.sub("", line)
        if _LOREM_IPSUM_RE.search(stripped):
            return False
    return True


def _strip_meta_placeholder_literals(line: str) -> str:
    """Replace only short inline placeholder literals or CI grep commands inside backticks."""
    def _repl(match: re.Match[str]) -> str:
        inner = match.group(2)
        if _META_LITERAL_SPAN_RE.match(inner) or _is_ci_grep_lint_command(inner):
            return " " * len(match.group(0))
        return match.group(0)

    return _INLINE_CODE_RE.sub(_repl, line)


def scan_placeholders(path: Path) -> list[str]:
    """Scan a deliverable for forbidden placeholder text, preserving HA `todo.*` & CI/meta-lint docs."""
    text = path.read_text(encoding="utf-8")
    is_markdown = path.suffix.lower() == ".md"
    violations: list[str] = []
    active_char: str | None = None
    active_len = 0

    for line_no, line in enumerate(text.splitlines(), start=1):
        in_fence = False
        if is_markdown:
            if active_char is None:
                m = _FENCE_BACKTICK_OPEN_RE.match(line) or _FENCE_TILDE_OPEN_RE.match(line)
                if m:
                    fence = m.group(1)
                    active_char = fence[0]
                    active_len = len(fence)
                    continue
            else:
                close_re = re.compile(rf"^\s*{re.escape(active_char)}{{{active_len},}}\s*$")
                if close_re.match(line):
                    active_char = None
                    active_len = 0
                    continue
                in_fence = True

        # Inside Markdown fenced code blocks, exempt ONLY actual CLI grep/rg multi-token lint commands
        # with no trailing comment or smuggled `TODO:` task (so `# pytest TODO|TBD - TODO: ...` FAILS!).
        if is_markdown and in_fence and _is_ci_grep_lint_command(line):
            continue

        # On non-fenced Markdown lines explaining a placeholder/lint gate, replace ONLY short backticked
        # placeholder literals/token-lists (never multi-word task descriptions like `TODO: write ...`).
        line_to_scan = line
        if is_markdown and not in_fence and _META_LINT_CONTEXT_RE.search(line):
            line_to_scan = _strip_meta_placeholder_literals(line)

        for label, pat in (*_UPPER_PLACEHOLDER_PATTERNS, *_CI_PLACEHOLDER_PATTERNS):
            if pat.search(line_to_scan):
                violations.append(f"{path.name}:{line_no} [{label}]: {line.strip()[:140]}")
                break

    return violations


# ---------------------------------------------------------------------------
# SQLite Introspection & Resilient Row-Builder Harness
# ---------------------------------------------------------------------------


def list_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def table_columns(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return [
        {
            "cid": r[0],
            "name": r[1],
            "type": (r[2] or "").upper(),
            "notnull": bool(r[3]),
            "dflt_value": r[4],
            "pk": int(r[5]),
        }
        for r in rows
    ]


def table_foreign_keys(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    rows = conn.execute(f'PRAGMA foreign_key_list("{table}")').fetchall()
    return [
        {"id": r[0], "seq": r[1], "table": r[2], "from": r[3], "to": r[4]}
        for r in rows
    ]


def table_ddl(conn: sqlite3.Connection, table: str) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND lower(name)=lower(?)",
        (table,),
    ).fetchone()
    return str(row[0]) if row and row[0] else ""


def table_triggers(conn: sqlite3.Connection, table: str | None = None) -> list[dict[str, Any]]:
    if table is None:
        rows = conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger' AND lower(tbl_name)=lower(?) ORDER BY name",
            (table,),
        ).fetchall()
    return [{"name": r[0], "tbl_name": r[1], "sql": r[2] or ""} for r in rows]


def table_unique_indexes(
    conn: sqlite3.Connection, table: str, *, include_pk: bool = False
) -> list[tuple[str, list[str]]]:
    idx_rows = conn.execute(f'PRAGMA index_list("{table}")').fetchall()
    uniques: list[tuple[str, list[str]]] = []
    for idx in idx_rows:
        idx_name = idx[1]
        is_unique = bool(idx[2])
        origin = str(idx[3]).lower() if len(idx) > 3 and idx[3] is not None else ""
        if is_unique and (include_pk or origin != "pk"):
            cols = [c[2] for c in conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()]
            uniques.append((idx_name, cols))
    return uniques


def find_table(
    conn: sqlite3.Connection,
    candidates: Sequence[str],
    patterns: Sequence[str] = (),
) -> str | None:
    """Resolve a logical table name via case-insensitive candidates then regex patterns."""
    actual = list_tables(conn)
    lower_map = {t.lower(): t for t in actual}
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for tbl in actual:
            if rx.search(tbl):
                return tbl
    return None


def find_column(
    conn: sqlite3.Connection,
    table: str,
    candidates: Sequence[str],
    patterns: Sequence[str] = (),
) -> str | None:
    cols = [c["name"] for c in table_columns(conn, table)]
    lower_map = {c.lower(): c for c in cols}
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for c in cols:
            if rx.search(c):
                return c
    return None


def extract_check_enum_values(ddl: str, col_name: str) -> list[str]:
    """Parse `CHECK (col_name IN ('a', 'b', ...))` literals (including multiline CHECKs) from SQLite DDL."""
    patterns = (
        re.compile(rf'\b"?{re.escape(col_name)}"?\b\s+IN\s*\(([^)]+)\)', re.IGNORECASE | re.DOTALL),
        re.compile(rf'\b"?{re.escape(col_name)}"?\b[^;,)]*?\bIN\s*\(([^)]+)\)', re.IGNORECASE | re.DOTALL),
    )
    for pattern in patterns:
        for m in pattern.finditer(ddl):
            vals = re.findall(r"'([^']*)'", m.group(1))
            if vals:
                return vals
    return []


_SYNTH_COUNTER = 0


def _next_counter() -> int:
    global _SYNTH_COUNTER
    _SYNTH_COUNTER += 1
    return _SYNTH_COUNTER


def _synthesize_col_value(col: dict[str, Any], ddl: str) -> Any:
    name = col["name"].lower()
    ctype = col["type"].upper()
    n = _next_counter()

    enum_vals = extract_check_enum_values(ddl, col["name"])
    if enum_vals:
        if "status" in name:
            lower_enum = {v.lower(): v for v in enum_vals}
            for cand in ("draft", "pending", "open", "unposted", "staged"):
                if cand in lower_enum:
                    return lower_enum[cand]
        return enum_vals[0]

    if "INT" in ctype:
        if name in ("is_posted", "posted"):
            return 0
        if any(
            tok in name
            for tok in (
                "previous_balance",
                "payments_received",
                "adjustments_credits",
                "adjustment",
                "tax_cents",
                "gst_cents",
                "cent_debt",
                "credit_cents",
                "credit_amount_cents",
            )
        ):
            return 0
        if any(tok in name for tok in ("amount", "cents", "debit", "credit", "charge", "total", "balance", "price", "cost", "rent", "principal", "limit", "days", "order", "weight")):
            return 100
        if "confidence" in name:
            return 95
        if name.startswith("is_") or name.endswith("_flag") or "enabled" in name or "active" in name:
            return 1
        return n

    if any(tok in ctype for tok in ("REAL", "FLOAT", "DOUBLE", "NUM")):
        if "confidence" in name or "score" in name:
            return 0.95
        return 1.0

    if "BLOB" in ctype:
        return b"synthetic-blob"

    # TEXT / generic
    if "hash" in name or "sha256" in name:
        return hashlib.sha256(f"synth-{name}-{n}".encode()).hexdigest()
    if "uuid" in name or name in ("id", "event_id", "ha_user_id", "external_tx_id", "account_id", "message_id") or name.endswith("_id"):
        return str(uuid.uuid4())
    if "email" in name or "sender" in name or "address" in name:
        return f"user{n}@example.org"
    if "currency" in name:
        return "AUD"
    if "role" in name:
        return "member"
    if "visibility" in name:
        return "PRIVATE_QUARANTINE"
    if "direction" in name:
        return "credit"
    if "category" in name:
        return "electricity"
    if ("date" in name or name in ("period_start", "period_end")) and not name.endswith("_at"):
        if "end" in name or "move_out" in name:
            return "2026-04-30"
        if "due" in name:
            return "2026-04-22"
        return "2026-04-01"
    if name.endswith("_at") or "timestamp" in name:
        return "2026-04-01T00:00:00Z"
    if "json" in name or "payload" in name or "metadata" in name or "details" in name:
        return "{}"
    return f"synth_{name}_{n}"


def insert_minimal_row(
    conn: sqlite3.Connection,
    table: str,
    overrides: dict[str, Any] | None = None,
    *,
    omit_columns: Sequence[str] = (),
    _depth: int = 0,
    _fk_cache: dict[str, Any] | None = None,
) -> Any:
    """Dynamically insert a minimal valid row into `table`, honoring FKs, CHECK enums, composite PKs & WITHOUT ROWID.

    Returns the inserted row's primary key value (int `lastrowid` or explicit PK).
    """
    assert _depth <= 6, f"FK recursion exceeded max depth while inserting into {table}"
    overrides = dict(overrides or {})
    omit_set = {c.lower() for c in omit_columns}
    fk_cache = _fk_cache if _fk_cache is not None else {}

    cols = table_columns(conn, table)
    fks = table_foreign_keys(conn, table)
    ddl = table_ddl(conn, table)
    fk_by_col = {fk["from"]: fk for fk in fks}

    pk_cols = [c for c in cols if c["pk"] > 0]
    pk_count = len(pk_cols)
    is_without_rowid = "WITHOUT ROWID" in ddl.upper()

    insert_data: dict[str, Any] = {}
    pk_col: dict[str, Any] | None = None

    for col in cols:
        cname = col["name"]
        if col["pk"] == 1:
            pk_col = col
        if cname.lower() in omit_set:
            continue
        if cname in overrides:
            insert_data[cname] = overrides[cname]
            continue

        # Skip single-column rowid alias INTEGER PRIMARY KEY (unless WITHOUT ROWID or FK-on-PK)
        if (
            pk_count == 1
            and col["pk"] == 1
            and col["type"] == "INTEGER"
            and not is_without_rowid
            and cname not in fk_by_col
        ):
            continue

        # Satisfy NOT NULL or PK foreign keys recursively (supporting non-PK UNIQUE targets)
        if cname in fk_by_col:
            fk = fk_by_col[cname]
            if col["notnull"] or col["pk"] > 0:
                parent_table = fk["table"]
                if parent_table.lower() == table.lower():
                    continue
                target_col = fk["to"]
                cache_key = f"{parent_table}::{target_col or ''}"
                if cache_key not in fk_cache:
                    parent_pk_val = insert_minimal_row(
                        conn, parent_table, _depth=_depth + 1, _fk_cache=fk_cache
                    )
                    parent_pks = [c["name"] for c in table_columns(conn, parent_table) if c["pk"] > 0]
                    if target_col and (len(parent_pks) != 1 or target_col.lower() != parent_pks[0].lower()):
                        if len(parent_pks) == 1:
                            row = conn.execute(
                                f'SELECT "{target_col}" FROM "{parent_table}" WHERE "{parent_pks[0]}" = ?',
                                (parent_pk_val,),
                            ).fetchone()
                        elif "WITHOUT ROWID" not in table_ddl(conn, parent_table).upper():
                            row = conn.execute(
                                f'SELECT "{target_col}" FROM "{parent_table}" ORDER BY rowid DESC LIMIT 1'
                            ).fetchone()
                        else:
                            row = conn.execute(
                                f'SELECT "{target_col}" FROM "{parent_table}" LIMIT 1'
                            ).fetchone()
                        assert row is not None, f"Failed to resolve FK target {parent_table}.{target_col}"
                        fk_cache[cache_key] = row[0]
                    else:
                        fk_cache[cache_key] = parent_pk_val
                insert_data[cname] = fk_cache[cache_key]
            continue

        # Let SQLite apply column DEFAULT when present (unless primary key)
        if col["dflt_value"] is not None and col["pk"] == 0:
            continue

        if col["notnull"] or col["pk"] > 0:
            insert_data[cname] = _synthesize_col_value(col, ddl)

    # Ensure settled_at is populated when effective status is 'SETTLED' (supports Contract #3 consistency CHECK)
    settled_col = next(
        (c for c in cols if c["name"].lower() == "settled_at" and c["name"].lower() not in omit_set),
        None,
    )
    if settled_col is not None and settled_col["name"] not in insert_data:
        status_col = next(
            (c for c in cols if c["name"].lower() in ("status", "tx_status", "transaction_status")),
            None,
        )
        eff_status: Any = None
        if status_col is not None:
            if status_col["name"] in insert_data:
                eff_status = insert_data[status_col["name"]]
            elif status_col["dflt_value"] is not None:
                eff_status = str(status_col["dflt_value"]).strip().strip("'\"")
        if isinstance(eff_status, str) and eff_status.upper() == "SETTLED":
            insert_data[settled_col["name"]] = (
                1775001900 if "INT" in settled_col["type"] else "2026-04-01T00:05:00Z"
            )

    if insert_data:
        col_sql = ", ".join(f'"{c}"' for c in insert_data.keys())
        placeholders = ", ".join("?" for _ in insert_data)
        cur = conn.execute(
            f'INSERT INTO "{table}" ({col_sql}) VALUES ({placeholders})',
            list(insert_data.values()),
        )
    else:
        cur = conn.execute(f'INSERT INTO "{table}" DEFAULT VALUES')

    if pk_col is not None and pk_col["name"] in insert_data:
        return insert_data[pk_col["name"]]
    return cur.lastrowid


# ---------------------------------------------------------------------------
# Shared Resilient Double-Entry Ledger Helpers (Denormalized & Normalized CoA)
# ---------------------------------------------------------------------------


def resolve_ledger_schema(conn: sqlite3.Connection) -> dict[str, Any]:
    """Introspect journal_entries & ledger_lines supporting denormalized strings, CoA FKs & all 3 post modes."""
    je_tbl = find_table(conn, ["journal_entries"], [r"journal_entr"])
    ll_tbl = find_table(
        conn, ["ledger_lines", "journal_lines", "ledger_entry_lines"], [r"ledger_line|journal_line"]
    )
    assert je_tbl and ll_tbl, (
        f"specs/schema.sql must define journal_entries & ledger_lines. Found: {list_tables(conn)}"
    )

    je_cols = table_columns(conn, je_tbl)
    ll_cols = table_columns(conn, ll_tbl)
    je_ddl = table_ddl(conn, je_tbl)

    je_pk = next((c["name"] for c in je_cols if c["pk"] == 1), "id")
    ll_pk = next((c["name"] for c in ll_cols if c["pk"] == 1), "id")
    je_desc_col = find_column(
        conn, je_tbl, ["description", "memo", "narrative", "reference", "notes"], [r"desc|memo|narr|ref"]
    )

    # Detect posting mechanism on journal_entries (status enum, is_posted int, or posted_at nullable)
    je_status_col = find_column(conn, je_tbl, ["status", "entry_status"], [r"status"])
    je_status_enum = extract_check_enum_values(je_ddl, je_status_col) if je_status_col else []
    je_is_posted_col = find_column(conn, je_tbl, ["is_posted", "posted"], [r"^is_posted$"])
    je_posted_at_col = find_column(conn, je_tbl, ["posted_at"], [r"^posted_at$"])
    je_cols_by_name = {c["name"]: c for c in je_cols}

    post_mode: str | None = None
    post_col: str | None = None
    draft_val: Any = None
    posted_val: Any = None

    unposted_syns = ("draft", "pending", "open", "unposted", "staged")
    posted_syns = ("posted", "finalized", "committed")
    if je_status_col is not None:
        lower_enum = {v.lower(): v for v in je_status_enum}
        found_draft = next((lower_enum[s] for s in unposted_syns if s in lower_enum), None)
        found_posted = next((lower_enum[s] for s in posted_syns if s in lower_enum), None)
        if found_draft is not None and found_posted is not None:
            post_mode = "status"
            post_col = je_status_col
            draft_val = found_draft
            posted_val = found_posted
        elif not je_status_enum and je_cols_by_name[je_status_col]["dflt_value"] is not None:
            dflt_clean = (
                str(je_cols_by_name[je_status_col]["dflt_value"]).strip().strip("'\"").lower()
            )
            if dflt_clean in unposted_syns:
                post_mode = "status"
                post_col = je_status_col
                draft_val = dflt_clean
                posted_val = "posted"

    if post_mode is None and je_is_posted_col is not None:
        post_mode = "is_posted"
        post_col = je_is_posted_col
        draft_val = 0
        posted_val = 1

    if post_mode is None and je_posted_at_col is not None and not je_cols_by_name[je_posted_at_col]["notnull"]:
        post_mode = "posted_at"
        post_col = je_posted_at_col
        draft_val = None
        posted_val = (
            1775001600
            if "INT" in je_cols_by_name[je_posted_at_col]["type"]
            else "2026-04-01T00:00:00Z"
        )

    ll_fks = table_foreign_keys(conn, ll_tbl)
    ll_fk_by_col = {fk["from"]: fk for fk in ll_fks}
    ll_je_fk = next(
        (fk["from"] for fk in ll_fks if fk["table"].lower() == je_tbl.lower()),
        find_column(conn, ll_tbl, ["journal_entry_id", "entry_id"], [r"journal.*id|entry.*id"]),
    )
    assert ll_je_fk, f"Cannot identify FK from {ll_tbl} to {je_tbl}"

    debit_col = find_column(conn, ll_tbl, ["debit_cents", "debit_amount_cents"], [r"debit.*cents"])
    credit_col = find_column(conn, ll_tbl, ["credit_cents", "credit_amount_cents"], [r"credit.*cents"])
    assert debit_col and credit_col, (
        f"{ll_tbl} must declare integer debit_cents and credit_cents columns (found {[c['name'] for c in ll_cols]})"
    )

    acct_col = find_column(
        conn,
        ll_tbl,
        ["account_code", "account_id", "ledger_account_id", "account_name", "account", "ledger_account"],
        [r"^(?:ledger_)?account(?:_id|_code|_name)?$"],
    )
    assert acct_col is not None, (
        f"{ll_tbl} must declare an account column (e.g., account_code, account_id, account_name). "
        f"Found: {[c['name'] for c in ll_cols]}"
    )
    acct_fk = ll_fk_by_col.get(acct_col)
    resident_fk_col = find_column(conn, ll_tbl, ["resident_id", "user_id"], [r"resident_id"])

    return {
        "je_tbl": je_tbl,
        "ll_tbl": ll_tbl,
        "je_pk": je_pk,
        "ll_pk": ll_pk,
        "je_status_col": je_status_col,
        "je_status_enum": je_status_enum,
        "je_posted_at_col": je_posted_at_col,
        "je_posted_at_type": je_cols_by_name[je_posted_at_col]["type"] if je_posted_at_col else "",
        "je_desc_col": je_desc_col,
        "post_mode": post_mode,
        "post_col": post_col,
        "draft_val": draft_val,
        "posted_val": posted_val,
        "ll_je_fk": ll_je_fk,
        "debit_col": debit_col,
        "credit_col": credit_col,
        "acct_col": acct_col,
        "acct_fk": acct_fk,
        "acct_cache": {},
        "resident_fk_col": resident_fk_col,
    }


def ensure_account_ref(conn: sqlite3.Connection, info: dict[str, Any], acct_label: str) -> Any:
    """Resolve `acct_label` directly or via a cached normalized Chart-of-Accounts FK parent row."""
    acct_fk = info["acct_fk"]
    if acct_fk is None:
        info["acct_cache"][acct_label] = acct_label
        return acct_label
    if acct_label in info["acct_cache"]:
        return info["acct_cache"][acct_label]

    parent_tbl = acct_fk["table"]
    target_col = acct_fk["to"]
    parent_cols = table_columns(conn, parent_tbl)
    parent_ddl = table_ddl(conn, parent_tbl)
    parent_pks = [c["name"] for c in parent_cols if c["pk"] > 0]

    overrides: dict[str, Any] = {}
    code_col = find_column(conn, parent_tbl, ["code", "account_code", "slug"], [r"code$"])
    name_col = find_column(conn, parent_tbl, ["name", "account_name", "label", "title"], [r"name$"])
    type_col = find_column(conn, parent_tbl, ["account_type", "type", "category", "kind"], [r"type$"])

    # Reuse pre-seeded Chart of Accounts row if already present in parent_tbl
    select_col = target_col or (parent_pks[0] if len(parent_pks) == 1 else code_col)
    lookup_cols: list[str] = []
    if code_col:
        lookup_cols.append(code_col)
    if target_col and target_col not in lookup_cols:
        tcol_meta_pre = next((c for c in parent_cols if c["name"].lower() == target_col.lower()), None)
        if tcol_meta_pre and "INT" not in tcol_meta_pre["type"]:
            lookup_cols.append(target_col)
    if name_col and name_col not in lookup_cols:
        lookup_cols.append(name_col)
    if select_col:
        for lcol in lookup_cols:
            existing = conn.execute(
                f'SELECT "{select_col}" FROM "{parent_tbl}" WHERE "{lcol}" = ? LIMIT 1',
                (acct_label,),
            ).fetchone()
            if existing is not None:
                info["acct_cache"][acct_label] = existing[0]
                return existing[0]

    if code_col:
        overrides[code_col] = acct_label
    if name_col and name_col != code_col:
        overrides[name_col] = acct_label
    if type_col:
        allowed = extract_check_enum_values(parent_ddl, type_col)
        if allowed:
            prefix = acct_label.split(":", 1)[0].lower()
            type_map = {
                "receivable": ("asset", "receivable"),
                "asset": ("asset",),
                "payable": ("liability", "payable"),
                "liability": ("liability",),
                "expense": ("expense",),
                "income": ("income", "revenue"),
                "revenue": ("revenue", "income"),
                "equity": ("equity",),
            }
            allowed_lower = {v.lower(): v for v in allowed}
            chosen = None
            for cand in type_map.get(prefix, (prefix,)):
                if cand in allowed_lower:
                    chosen = allowed_lower[cand]
                    break
            overrides[type_col] = chosen or allowed[0]

    if target_col:
        tcol_meta = next((c for c in parent_cols if c["name"].lower() == target_col.lower()), None)
        if tcol_meta and "INT" not in tcol_meta["type"] and tcol_meta["name"] not in overrides:
            overrides[tcol_meta["name"]] = acct_label

    parent_pk_val = insert_minimal_row(conn, parent_tbl, overrides=overrides)
    if target_col and (len(parent_pks) != 1 or target_col.lower() != parent_pks[0].lower()):
        if len(parent_pks) == 1:
            row = conn.execute(
                f'SELECT "{target_col}" FROM "{parent_tbl}" WHERE "{parent_pks[0]}" = ?',
                (parent_pk_val,),
            ).fetchone()
        else:
            lookup_col = code_col or target_col
            row = conn.execute(
                f'SELECT "{target_col}" FROM "{parent_tbl}" WHERE "{lookup_col}" = ?',
                (acct_label,),
            ).fetchone()
        assert row is not None, f"Failed to resolve account FK target {parent_tbl}.{target_col}"
        ref_val = row[0]
    else:
        ref_val = parent_pk_val

    info["acct_cache"][acct_label] = ref_val
    return ref_val


def finalize_journal_entry(conn: sqlite3.Connection, info: dict[str, Any], je_id: Any) -> None:
    """Transition a draft journal entry to posted using the schema's detected posting mechanism."""
    if info["post_mode"] is None or info["post_col"] is None:
        return
    set_clauses = [f'"{info["post_col"]}" = ?']
    params: list[Any] = [info["posted_val"]]
    if (
        info["post_mode"] in ("status", "is_posted")
        and info["je_posted_at_col"]
        and info["je_posted_at_col"] != info["post_col"]
    ):
        posted_ts = 1775001600 if "INT" in info["je_posted_at_type"] else "2026-04-01T00:00:00Z"
        set_clauses.append(f'"{info["je_posted_at_col"]}" = ?')
        params.append(posted_ts)
    params.append(je_id)
    conn.execute(
        f'UPDATE "{info["je_tbl"]}" SET {", ".join(set_clauses)} WHERE "{info["je_pk"]}" = ?',
        params,
    )


def post_journal_entry(
    conn: sqlite3.Connection,
    info: dict[str, Any],
    description: str,
    lines: Sequence[tuple[str, int, int, Any]],
    *,
    finalize: bool = True,
) -> tuple[Any, list[Any]]:
    """Insert a double-entry journal entry + ledger lines, optionally finalizing draft->posted.

    Each line is `(account_label, debit_cents, credit_cents, resident_id_or_None)`.
    """
    je_overrides: dict[str, Any] = {}
    if info["je_desc_col"]:
        je_overrides[info["je_desc_col"]] = description
    if info["post_mode"] is not None and info["post_col"] is not None:
        je_overrides[info["post_col"]] = info["draft_val"]

    je_id = insert_minimal_row(conn, info["je_tbl"], overrides=je_overrides)
    line_ids: list[Any] = []
    for acct_label, dr, cr, res_id in lines:
        acct_val = ensure_account_ref(conn, info, acct_label)
        ll_overrides: dict[str, Any] = {
            info["ll_je_fk"]: je_id,
            info["debit_col"]: dr,
            info["credit_col"]: cr,
            info["acct_col"]: acct_val,
        }
        if info["resident_fk_col"] and res_id is not None:
            ll_overrides[info["resident_fk_col"]] = res_id
        line_ids.append(insert_minimal_row(conn, info["ll_tbl"], overrides=ll_overrides))

    if finalize:
        finalize_journal_entry(conn, info, je_id)
    return je_id, line_ids


def assert_all_journal_entries_balanced(conn: sqlite3.Connection, info: dict[str, Any]) -> None:
    rows = conn.execute(
        f'SELECT "{info["ll_je_fk"]}", SUM("{info["debit_col"]}"), SUM("{info["credit_col"]}") '
        f'FROM "{info["ll_tbl"]}" GROUP BY "{info["ll_je_fk"]}"'
    ).fetchall()
    assert rows, "Expected at least one journal entry with ledger lines"
    for je_id, total_dr, total_cr in rows:
        assert total_dr == total_cr and total_dr > 0, (
            f"Unbalanced journal entry {je_id}: SUM(debit)={total_dr} != SUM(credit)={total_cr}"
        )


# ---------------------------------------------------------------------------
# Pure-Python Exact Integer/Fraction Reference Engines (Contract #4 & #3)
# ---------------------------------------------------------------------------


def hamilton_split_with_cent_debt(
    principal_cents: int,
    weights: dict[str, int],
    cent_debt: dict[str, Fraction] | None = None,
) -> tuple[dict[str, int], dict[str, Fraction]]:
    """Exact Hamilton (Largest Remainder) split with rotating cent-debt tie-breaker.

    Uses exact `Fraction` arithmetic (zero IEEE 754 floats):
      - `sum(allocations.values()) == principal_cents` identically (including negative credits).
      - Over N bills with equal weights, per-resident rounding bias converges strictly to 0.
    """
    assert weights, "weights must be non-empty"
    total_weight = sum(weights.values())
    assert total_weight > 0, "total_weight must be positive"

    debt: dict[str, Fraction] = {
        r: (cent_debt[r] if cent_debt and r in cent_debt else Fraction(0))
        for r in weights
    }

    exact: dict[str, Fraction] = {
        r: Fraction(principal_cents * w, total_weight) for r, w in weights.items()
    }
    base: dict[str, int] = {r: math.floor(exact[r]) for r in weights}
    remainders: dict[str, Fraction] = {r: exact[r] - base[r] for r in weights}
    leftover = principal_cents - sum(base.values())

    # Sort descending by (largest fractional remainder, highest accumulated cent_debt, deterministic ID)
    # Note: cent_debt[r] = sum(exact - allocated); a resident who previously overpaid has negative debt,
    # while a resident who previously underpaid has positive debt and is next in line to pay the extra cent.
    order = sorted(
        weights.keys(),
        key=lambda r: (remainders[r], debt[r], r),
        reverse=True,
    )
    allocations = dict(base)
    for r in order[:leftover]:
        allocations[r] += 1

    updated_debt = {r: debt[r] + (exact[r] - allocations[r]) for r in weights}
    assert sum(allocations.values()) == principal_cents
    return allocations, updated_debt


def prorate_by_occupancy_days(
    principal_cents: int,
    period_start: datetime.date,
    period_end: datetime.date,
    room_slots: int,
    occupancies: Sequence[tuple[str, datetime.date, datetime.date]],
    vacancy_policy: str,
) -> dict[str, int]:
    """Day-by-day inclusive `[period_start, period_end]` occupancy proration with exact Hamilton rounding."""
    assert vacancy_policy in VACANCY_POLICIES, f"Invalid vacancy_policy: {vacancy_policy}"
    total_days = (period_end - period_start).days + 1
    assert total_days > 0, "period_end must be >= period_start"

    daily_cost = Fraction(principal_cents, total_days)
    entitlements: dict[str, Fraction] = {}

    for offset in range(total_days):
        day = period_start + datetime.timedelta(days=offset)
        active = [r for r, s, e in occupancies if s <= day <= e]
        vacant_slots = max(0, room_slots - len(active))

        if vacancy_policy == "absorb_by_active":
            if active:
                share = daily_cost / len(active)
                for r in active:
                    entitlements[r] = entitlements.get(r, Fraction(0)) + share
            else:
                entitlements["__house_fund__"] = (
                    entitlements.get("__house_fund__", Fraction(0)) + daily_cost
                )
        elif vacancy_policy == "charge_house_fund":
            denom = max(room_slots, len(active))
            slot_share = daily_cost / denom
            for r in active:
                entitlements[r] = entitlements.get(r, Fraction(0)) + slot_share
            if vacant_slots > 0:
                entitlements["__house_fund__"] = (
                    entitlements.get("__house_fund__", Fraction(0)) + slot_share * vacant_slots
                )
        elif vacancy_policy == "charge_landlord":
            denom = max(room_slots, len(active))
            slot_share = daily_cost / denom
            for r in active:
                entitlements[r] = entitlements.get(r, Fraction(0)) + slot_share
            if vacant_slots > 0:
                entitlements["__landlord__"] = (
                    entitlements.get("__landlord__", Fraction(0)) + slot_share * vacant_slots
                )

    base = {k: math.floor(v) for k, v in entitlements.items()}
    rem = {k: entitlements[k] - base[k] for k in entitlements}
    leftover = principal_cents - sum(base.values())
    for k in sorted(entitlements.keys(), key=lambda key: (rem[key], key), reverse=True)[:leftover]:
        base[k] += 1

    assert sum(base.values()) == principal_cents
    return base


def compute_bank_dedup_hash(
    account_id: str,
    occurred_date: str,
    direction: str,
    amount_cents: int,
    description: str,
    running_balance_cents: int | None,
) -> str:
    """Canonical SHA-256 hex dedup hash incorporating optional running balance (CommBank CSV safe)."""
    norm_desc = " ".join(description.strip().lower().split())
    bal_part = "" if running_balance_cents is None else str(running_balance_cents)
    raw = f"{account_id}|{occurred_date}|{direction}|{amount_cents}|{norm_desc}|{bal_part}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def can_upgrade_tentative_event(
    tentative: dict[str, Any], authoritative: dict[str, Any]
) -> bool:
    """Contract #3 cross-source upgrade rule: tentative_push/verified_dkim_email -> authoritative within +-3d."""
    if tentative.get("trust_level") not in {"tentative_push", "verified_dkim_email"}:
        return False
    if authoritative.get("trust_level") not in {"authoritative_api", "authoritative_file"}:
        return False
    if tentative.get("account_id") != authoritative.get("account_id"):
        return False
    if tentative.get("direction") != authoritative.get("direction"):
        return False
    if tentative.get("amount_cents") != authoritative.get("amount_cents"):
        return False

    t1 = datetime.datetime.fromisoformat(tentative["occurred_at"])
    t2 = datetime.datetime.fromisoformat(authoritative["occurred_at"])
    if abs(t2 - t1) > datetime.timedelta(days=3):
        return False

    # Reference similarity check
    for ref_key in ("osko_reference", "bpay_crn"):
        v1, v2 = tentative.get(ref_key), authoritative.get(ref_key)
        if v1 and v2 and str(v1).strip().lower() == str(v2).strip().lower():
            return True

    tokens1 = {w for w in re.findall(r"[a-z0-9]{3,}", str(tentative.get("description", "")).lower())}
    tokens2 = {w for w in re.findall(r"[a-z0-9]{3,}", str(authoritative.get("description", "")).lower())}
    return bool(tokens1 & tokens2)


# ---------------------------------------------------------------------------
# Canonical Payload Builders (Strictly Conforming to Contracts #2 and #3)
# ---------------------------------------------------------------------------


def make_valid_bill_payload(
    schema: dict[str, Any], **overrides: Any
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": resolve_schema_version(schema),
        "vendor_name": "Origin Energy",
        "category": "electricity",
        "currency": "AUD",
        "issue_date": "2026-04-01",
        "due_date": "2026-04-22",
        "period_start": "2026-01-01",
        "period_end": "2026-03-31",
        "new_charges_cents": 33000,
        "previous_balance_cents": 0,
        "payments_received_cents": 0,
        "adjustments_credits_cents": 0,
        "tax_cents": 3000,
        "total_amount_due_cents": 33000,
        "meter_read_type": "actual",
        "payment_method": "manual",
        "extraction_tier": "template",
        "confidence_score": 0.97,
        "validation_status": "PASS",
        "payment_refs": {
            "bpay_biller_code": "10652",
            "bpay_crn": "400012345678",
            "bpay_crn_type": "fixed",
        },
        "utility_identifiers": {
            "nmi": "63051234567",
            "account_ref": "A-99887766",
            "invoice_number": "OE-2026-0001",
        },
        "usage": {
            "quantity": 845.5,
            "unit": "kWh",
        },
    }
    payload.update(overrides)
    return payload


def make_valid_bank_event_payload(
    schema: dict[str, Any], **overrides: Any
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": resolve_schema_version(schema),
        "event_id": str(uuid.uuid4()),
        "external_tx_id": "up-tx-9f8e7d6c5b4a",
        "dedup_hash": hashlib.sha256(b"default-valid-bank-event").hexdigest(),
        "source_adapter": "up_api",
        "trust_level": "authoritative_api",
        "status": "SETTLED",
        "account_id": "acct-house-essentials-01",
        "direction": "credit",
        "amount_cents": 25000,
        "currency": "AUD",
        "occurred_at": "2026-04-02T01:30:00Z",
        "settled_at": "2026-04-02T01:31:00Z",
        "running_balance_cents": 150000,
        "counterparty_name": "Alex Chen",
        "description": "Osko Fast Transfer Rent Week 14",
        "payment_rail": "npp_osko",
        "bpay_biller_code": None,
        "bpay_crn": None,
        "osko_reference": "ALEX-RENT-W14",
        "visibility_scope": "SHARED_HOUSE",
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# Pytest Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def workspace_root(request: pytest.FixtureRequest) -> Path:
    cli_val = request.config.getoption("--workspace-root")
    if cli_val:
        return Path(cli_val).resolve()
    for env_key in ("SHAREHOUSE_WORKSPACE", "SHAREHOUSE_WORKSPACE_ROOT"):
        env_val = os.environ.get(env_key)
        if env_val:
            return Path(env_val).resolve()
    return DEFAULT_WORKSPACE.resolve()


@pytest.fixture(scope="session")
def workspace(workspace_root: Path) -> Path:
    return workspace_root


@pytest.fixture(scope="session")
def docs_dir(workspace_root: Path) -> Path:
    return workspace_root / "docs"


@pytest.fixture(scope="session")
def specs_dir(workspace_root: Path) -> Path:
    return workspace_root / "specs"


@pytest.fixture(scope="session")
def readme_path(workspace_root: Path) -> Path:
    return workspace_root / "README.md"


@pytest.fixture(scope="session")
def all_deliverable_paths(workspace_root: Path) -> list[Path]:
    return [workspace_root / rel for rel in REQUIRED_DELIVERABLES]


@pytest.fixture(scope="session")
def all_markdown_paths(workspace_root: Path) -> list[Path]:
    return [workspace_root / "README.md", *(workspace_root / rel for rel in REQUIRED_DOCS)]


@pytest.fixture(scope="session")
def research_doc_paths(workspace_root: Path) -> list[Path]:
    return [workspace_root / rel for rel in RESEARCH_DOCS]


@pytest.fixture(scope="session")
def config_yaml(specs_dir: Path) -> dict[str, Any]:
    data = load_yaml(specs_dir / "config.yaml")
    assert isinstance(data, dict), "specs/config.yaml must parse as a YAML mapping"
    return data


@pytest.fixture(scope="session")
def repository_yaml(specs_dir: Path) -> dict[str, Any]:
    data = load_yaml(specs_dir / "repository.yaml")
    assert isinstance(data, dict), "specs/repository.yaml must parse as a YAML mapping"
    return data


@pytest.fixture(scope="session")
def vendor_template_yaml(specs_dir: Path) -> dict[str, Any]:
    data = load_yaml(specs_dir / "vendor-template-example.yaml")
    assert isinstance(data, dict), "specs/vendor-template-example.yaml must parse as a YAML mapping"
    return data


@pytest.fixture(scope="session")
def openapi_spec(specs_dir: Path) -> dict[str, Any]:
    data = load_yaml(specs_dir / "openapi.yaml")
    assert isinstance(data, dict), "specs/openapi.yaml must parse as a YAML mapping"
    return data


@pytest.fixture(scope="session")
def bill_extraction_schema(specs_dir: Path) -> dict[str, Any]:
    data = load_json(specs_dir / "bill-extraction.schema.json")
    assert isinstance(data, dict), "specs/bill-extraction.schema.json must be a JSON object"
    return data


@pytest.fixture(scope="session")
def bank_tx_event_schema(specs_dir: Path) -> dict[str, Any]:
    data = load_json(specs_dir / "bank-transaction-event.schema.json")
    assert isinstance(data, dict), "specs/bank-transaction-event.schema.json must be a JSON object"
    return data


@pytest.fixture(scope="session")
def apparmor_text(specs_dir: Path) -> str:
    p = specs_dir / "apparmor.txt"
    assert p.exists(), f"Missing AppArmor profile: {p}"
    return p.read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def schema_sql_text(specs_dir: Path) -> str:
    p = specs_dir / "schema.sql"
    assert p.exists(), f"Missing SQLite DDL: {p}"
    return p.read_text(encoding="utf-8")


@pytest.fixture()
def sqlite_mem_db(schema_sql_text: str) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(schema_sql_text)
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture()
def sqlite_file_db(schema_sql_text: str, tmp_path: Path) -> Iterator[sqlite3.Connection]:
    db_path = tmp_path / "sharehouse_test.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(schema_sql_text)
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture(scope="session")
def e2e() -> SimpleNamespace:
    """Expose all constants, parsers, validators, SQLite harness & reference engines via one fixture."""
    return SimpleNamespace(
        # Constants
        REQUIRED_DOCS=REQUIRED_DOCS,
        RESEARCH_DOCS=RESEARCH_DOCS,
        REQUIRED_SPECS=REQUIRED_SPECS,
        REQUIRED_DELIVERABLES=REQUIRED_DELIVERABLES,
        REQUIRED_ARCHS=REQUIRED_ARCHS,
        FORBIDDEN_ARCHS=FORBIDDEN_ARCHS,
        RBAC_ROLES=RBAC_ROLES,
        BILL_REQUIRED_FIELDS=BILL_REQUIRED_FIELDS,
        BILL_MONETARY_FIELDS=BILL_MONETARY_FIELDS,
        BILL_CATEGORIES=BILL_CATEGORIES,
        METER_READ_TYPES=METER_READ_TYPES,
        PAYMENT_METHODS=PAYMENT_METHODS,
        EXTRACTION_TIERS=EXTRACTION_TIERS,
        VALIDATION_STATUSES=VALIDATION_STATUSES,
        BPAY_CRN_TYPES=BPAY_CRN_TYPES,
        USAGE_UNITS=USAGE_UNITS,
        BANK_REQUIRED_FIELDS=BANK_REQUIRED_FIELDS,
        BANK_SOURCE_ADAPTERS=BANK_SOURCE_ADAPTERS,
        BANK_TRUST_LEVELS=BANK_TRUST_LEVELS,
        BANK_TX_STATUSES=BANK_TX_STATUSES,
        BANK_DIRECTIONS=BANK_DIRECTIONS,
        PAYMENT_RAILS=PAYMENT_RAILS,
        VISIBILITY_SCOPES=VISIBILITY_SCOPES,
        VACANCY_POLICIES=VACANCY_POLICIES,
        CUSTOM_HA_EVENTS=CUSTOM_HA_EVENTS,
        PROHIBITED_BANK_ADAPTERS=PROHIBITED_BANK_ADAPTERS,
        PLACEHOLDER_HOSTS=PLACEHOLDER_HOSTS,
        # Loaders & validators
        load_yaml=load_yaml,
        load_yaml_text=load_yaml_text,
        load_json=load_json,
        check_meta_schema_2020_12=check_meta_schema_2020_12,
        validate_json_schema=validate_json_schema,
        validate_json_schema_batch=validate_json_schema_batch,
        resolve_json_pointer=resolve_json_pointer,
        collect_all_refs=collect_all_refs,
        resolve_schema_node=resolve_schema_node,
        resolve_schema_node_with_context=resolve_schema_node_with_context,
        extract_schema_types=extract_schema_types,
        extract_schema_enum=extract_schema_enum,
        extract_schema_properties=extract_schema_properties,
        resolve_schema_version=resolve_schema_version,
        normalize_ha_map=normalize_ha_map,
        get_effective_openapi_paths=get_effective_openapi_paths,
        # Markdown & scanning
        strip_fenced_code_blocks=strip_fenced_code_blocks,
        strip_markdown_non_prose=strip_markdown_non_prose,
        extract_relative_markdown_links=extract_relative_markdown_links,
        scan_placeholders=scan_placeholders,
        # SQLite harness
        list_tables=list_tables,
        table_columns=table_columns,
        table_foreign_keys=table_foreign_keys,
        table_ddl=table_ddl,
        table_triggers=table_triggers,
        table_unique_indexes=table_unique_indexes,
        find_table=find_table,
        find_column=find_column,
        extract_check_enum_values=extract_check_enum_values,
        insert_minimal_row=insert_minimal_row,
        resolve_ledger_schema=resolve_ledger_schema,
        ensure_account_ref=ensure_account_ref,
        finalize_journal_entry=finalize_journal_entry,
        post_journal_entry=post_journal_entry,
        assert_all_journal_entries_balanced=assert_all_journal_entries_balanced,
        # Reference engines & builders
        hamilton_split_with_cent_debt=hamilton_split_with_cent_debt,
        prorate_by_occupancy_days=prorate_by_occupancy_days,
        compute_bank_dedup_hash=compute_bank_dedup_hash,
        can_upgrade_tentative_event=can_upgrade_tentative_event,
        make_valid_bill_payload=make_valid_bill_payload,
        make_valid_bank_event_payload=make_valid_bank_event_payload,
    )
