"""Stage 3A YAML vendor template compiler & linear-time regex extractor."""

from __future__ import annotations

import importlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

from sharehouse.ingestion.pdf_extractor import normalize_nbsp

sre_parse: Any = importlib.import_module("re._parser")

logger = logging.getLogger(__name__)

DEFAULT_TEMPLATE_PATH = (
    Path(__file__).resolve().parents[3] / "specs" / "vendor-template-example.yaml"
)

_NESTED_QUANTIFIER_RE = re.compile(r"\([^)]*[+*][^)]*\)[+*]")
_ISO_DATE_FALLBACKS = ("%Y-%m-%d", "%d %b %Y", "%d %B %Y", "%d/%m/%Y", "%d-%m-%Y")


def _walk_regex_ast(
    subpattern: Any,
    *,
    in_repeat: bool,
    allow_canonical_features: bool,
    context: str,
) -> None:
    for op, av in subpattern:
        if op in (sre_parse.MAX_REPEAT, sre_parse.MIN_REPEAT, sre_parse.POSSESSIVE_REPEAT):
            _mn, mx, inner = av
            if mx > 1:
                if in_repeat:
                    if not allow_canonical_features:
                        raise ValueError(f"Nested quantifier rejected in {context}")
                    # Even for canonical templates, require an explicit disjoint literal/class prefix inside inner
                    first_op = inner[0][0] if inner else None
                    if first_op not in (sre_parse.LITERAL, sre_parse.IN):
                        raise ValueError(
                            f"Unbounded nested quantifier without disjoint separator rejected in {context}"
                        )
                _walk_regex_ast(
                    inner,
                    in_repeat=True,
                    allow_canonical_features=allow_canonical_features,
                    context=context,
                )
            else:
                _walk_regex_ast(
                    inner,
                    in_repeat=in_repeat,
                    allow_canonical_features=allow_canonical_features,
                    context=context,
                )
        elif op == sre_parse.SUBPATTERN:
            _walk_regex_ast(
                av[-1],
                in_repeat=in_repeat,
                allow_canonical_features=allow_canonical_features,
                context=context,
            )
        elif op == sre_parse.BRANCH:
            if in_repeat:
                raise ValueError(f"Quantified alternation rejected in {context}")
            for branch in av[1]:
                _walk_regex_ast(
                    branch,
                    in_repeat=in_repeat,
                    allow_canonical_features=allow_canonical_features,
                    context=context,
                )
        elif op in (sre_parse.ASSERT, sre_parse.ASSERT_NOT):
            if not allow_canonical_features:
                raise ValueError(f"Lookaround assertion rejected in {context}")
            _walk_regex_ast(
                av[1],
                in_repeat=in_repeat,
                allow_canonical_features=allow_canonical_features,
                context=context,
            )
        elif op == sre_parse.GROUPREF:
            raise ValueError(f"Backreference rejected in {context}")


def _assert_linear_time_regex(
    pattern: str,
    context: str,
    *,
    allow_canonical_features: bool = False,
) -> re.Pattern[str]:
    if len(pattern) > 1024:
        raise ValueError(f"Regex too long in {context}")
    if _NESTED_QUANTIFIER_RE.search(pattern) and not allow_canonical_features:
        raise ValueError(f"Potential catastrophic backtracking regex rejected in {context}")
    parsed = sre_parse.parse(pattern)
    _walk_regex_ast(
        parsed,
        in_repeat=False,
        allow_canonical_features=allow_canonical_features,
        context=context,
    )
    return re.compile(pattern)


def decimal_to_int64_cents(raw: str, *, force_negative: bool = False) -> int:
    """Parse currency string purely via Decimal (zero IEEE 754 float), supporting CR suffix."""
    cleaned = normalize_nbsp(raw).strip()
    upper = cleaned.upper()
    has_cr = upper.endswith("CR")
    if has_cr:
        cleaned = cleaned[:-2].strip()
    cleaned = cleaned.replace("$", "").replace(",", "").replace(" ", "")
    neg = cleaned.startswith("-")
    if cleaned.startswith(("+", "-")):
        cleaned = cleaned[1:]
    try:
        dec = Decimal(cleaned) * Decimal(100)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid currency literal: {raw!r}") from exc
    cents = int(dec.to_integral_value())
    if force_negative or has_cr or neg:
        return -abs(cents)
    return cents


def _parse_date_with_formats(raw: str, formats: list[str]) -> str:
    cleaned = " ".join(normalize_nbsp(raw).strip().split())
    for fmt in [*formats, *_ISO_DATE_FALLBACKS]:
        try:
            return datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"Unable to parse date literal {raw!r}")


def _set_nested(target: dict[str, Any], dotted_key: str, value: Any) -> None:
    parts = dotted_key.split(".")
    cur = target
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def _get_nested(target: dict[str, Any], dotted_key: str) -> Any:
    cur: Any = target
    for part in dotted_key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


@dataclass
class CompiledVendorTemplate:
    template_id: str
    vendor_name: str
    vendor_slug: str
    country: str
    category: str
    currency: str
    gst_mode: str
    tax_rate_bps: int
    default_payment_method: str
    from_domains: tuple[str, ...]
    dkim_domains: tuple[str, ...]
    subject_patterns: tuple[re.Pattern[str], ...]
    exclude_subject_patterns: tuple[re.Pattern[str], ...]
    attachment_filename_patterns: tuple[re.Pattern[str], ...]
    content_keywords: tuple[str, ...]
    min_keyword_hits: int
    date_input_formats: list[str]
    fields_spec: dict[str, dict[str, Any]]
    compiled_fields: dict[str, re.Pattern[str]] = field(default_factory=dict)
    compiled_nullable: dict[str, re.Pattern[str]] = field(default_factory=dict)
    compiled_negate_label: dict[str, re.Pattern[str]] = field(default_factory=dict)
    compiled_validate: dict[str, re.Pattern[str]] = field(default_factory=dict)
    compiled_ordered_rules: dict[str, list[tuple[re.Pattern[str], str]]] = field(
        default_factory=dict
    )
    line_items_spec: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_yaml_dict(
        cls,
        raw: dict[str, Any],
        *,
        allow_canonical_features: bool = False,
    ) -> CompiledVendorTemplate:
        tid = str(raw["template_id"])
        matchers = raw.get("matchers") or {}
        prep = raw.get("preprocessing") or {}
        fields_spec: dict[str, dict[str, Any]] = dict(raw.get("fields") or {})

        subj_pats = tuple(
            _assert_linear_time_regex(
                str(p), f"{tid}.subject", allow_canonical_features=allow_canonical_features
            )
            for p in (matchers.get("subject_patterns") or [])
        )
        excl_pats = tuple(
            _assert_linear_time_regex(
                str(p), f"{tid}.exclude_subject", allow_canonical_features=allow_canonical_features
            )
            for p in (matchers.get("exclude_subject_patterns") or [])
        )
        att_pats = tuple(
            _assert_linear_time_regex(
                str(p),
                f"{tid}.attachment_filename",
                allow_canonical_features=allow_canonical_features,
            )
            for p in (matchers.get("attachment_filename_patterns") or [])
        )

        compiled_fields: dict[str, re.Pattern[str]] = {}
        compiled_nullable: dict[str, re.Pattern[str]] = {}
        compiled_negate: dict[str, re.Pattern[str]] = {}
        compiled_validate: dict[str, re.Pattern[str]] = {}
        compiled_ordered: dict[str, list[tuple[re.Pattern[str], str]]] = {}

        for fname, fspec in fields_spec.items():
            if "regex" in fspec and fspec["regex"]:
                compiled_fields[fname] = _assert_linear_time_regex(
                    str(fspec["regex"]),
                    f"{tid}.{fname}",
                    allow_canonical_features=allow_canonical_features,
                )
            if fspec.get("nullable_when_matches"):
                compiled_nullable[fname] = _assert_linear_time_regex(
                    str(fspec["nullable_when_matches"]),
                    f"{tid}.{fname}.nullable",
                    allow_canonical_features=allow_canonical_features,
                )
            if fspec.get("negate_when_label_matches"):
                compiled_negate[fname] = _assert_linear_time_regex(
                    str(fspec["negate_when_label_matches"]),
                    f"{tid}.{fname}.negate",
                    allow_canonical_features=allow_canonical_features,
                )
            if fspec.get("validate_pattern"):
                compiled_validate[fname] = _assert_linear_time_regex(
                    str(fspec["validate_pattern"]),
                    f"{tid}.{fname}.validate",
                    allow_canonical_features=allow_canonical_features,
                )
            if fspec.get("ordered_rules"):
                rules_list: list[tuple[re.Pattern[str], str]] = []
                for idx, rule in enumerate(fspec["ordered_rules"]):
                    pat = _assert_linear_time_regex(
                        str(rule["pattern"]),
                        f"{tid}.{fname}.ordered[{idx}]",
                        allow_canonical_features=allow_canonical_features,
                    )
                    rules_list.append((pat, str(rule["value"])))
                compiled_ordered[fname] = rules_list

        line_items_spec = dict(raw.get("line_items_table") or {})
        if line_items_spec:
            hdr_pats = line_items_spec.get("header_patterns") or {}
            for hk, hp in hdr_pats.items():
                if hp:
                    _assert_linear_time_regex(
                        str(hp),
                        f"{tid}.line_items_table.header_patterns.{hk}",
                        allow_canonical_features=allow_canonical_features,
                    )
            for r_idx, rule in enumerate(line_items_spec.get("charge_type_rules") or []):
                if rule.get("pattern"):
                    _assert_linear_time_regex(
                        str(rule["pattern"]),
                        f"{tid}.line_items_table.charge_type_rules[{r_idx}]",
                        allow_canonical_features=allow_canonical_features,
                    )

        return cls(
            template_id=tid,
            vendor_name=str(raw["vendor_name"]),
            vendor_slug=str(raw["vendor_slug"]),
            country=str(raw.get("country", "AU")),
            category=str(raw["category"]),
            currency=str(raw.get("currency", "AUD")),
            gst_mode=str(raw.get("gst_mode", "gst_inclusive_10pct")),
            tax_rate_bps=int(raw.get("tax_rate_bps", 1000)),
            default_payment_method=str(raw.get("default_payment_method", "manual")),
            from_domains=tuple(str(d).lower() for d in (matchers.get("from_domains") or [])),
            dkim_domains=tuple(str(d).lower() for d in (matchers.get("dkim_domains") or [])),
            subject_patterns=subj_pats,
            exclude_subject_patterns=excl_pats,
            attachment_filename_patterns=att_pats,
            content_keywords=tuple(str(k) for k in (matchers.get("content_keywords") or [])),
            min_keyword_hits=int(matchers.get("min_keyword_hits", 2)),
            date_input_formats=[
                str(fmt) for fmt in (prep.get("date_input_formats") or _ISO_DATE_FALLBACKS)
            ],
            fields_spec=fields_spec,
            compiled_fields=compiled_fields,
            compiled_nullable=compiled_nullable,
            compiled_negate_label=compiled_negate,
            compiled_validate=compiled_validate,
            compiled_ordered_rules=compiled_ordered,
            line_items_spec=line_items_spec,
        )

    def matches(
        self,
        text: str,
        *,
        from_domain: str | None = None,
        subject: str | None = None,
        filename: str | None = None,
    ) -> bool:
        if subject and any(p.search(subject) for p in self.exclude_subject_patterns):
            return False
        norm_text = normalize_nbsp(text)
        text_lower = norm_text.lower()
        hits = sum(1 for kw in self.content_keywords if kw.lower() in text_lower)
        if hits >= self.min_keyword_hits:
            return True
        if (
            from_domain
            and any(
                from_domain.lower() == d or from_domain.lower().endswith(f".{d}")
                for d in self.from_domains
            )
            and hits >= 1
        ):
            return True
        if subject and any(p.search(subject) for p in self.subject_patterns) and hits >= 1:
            return True
        return bool(
            filename
            and any(p.search(filename) for p in self.attachment_filename_patterns)
            and hits >= 1
        )

    def _apply_postprocess(
        self,
        raw_val: str,
        steps: list[str],
        *,
        force_negative: bool = False,
    ) -> Any:
        val: Any = raw_val
        for step in steps:
            if step == "strip":
                val = str(val).strip()
            elif step == "strip_spaces":
                val = re.sub(r"\s+", "", str(val))
            elif step == "strip_commas":
                val = str(val).replace(",", "")
            elif step == "upper":
                val = str(val).upper()
            elif step == "parse_iso_date":
                val = _parse_date_with_formats(str(val), self.date_input_formats)
            elif step == "decimal_to_int64_cents":
                val = decimal_to_int64_cents(str(val), force_negative=force_negative)
            elif step == "decimal_to_uint64_cents":
                val = abs(decimal_to_int64_cents(str(val), force_negative=False))
            elif step == "parse_decimal_number":
                val = float(Decimal(str(val).strip()))
        return val

    def _extract_line_items(
        self,
        tables: list[list[list[str | None]]],
    ) -> list[dict[str, Any]] | None:
        if not tables or not self.line_items_spec.get("enabled"):
            return None
        hdr_pats = self.line_items_spec.get("header_patterns") or {}
        desc_re = re.compile(str(hdr_pats.get("description", r"(?i)description")))
        qty_re = re.compile(str(hdr_pats.get("quantity", r"(?i)usage|qty|quantity|days")))
        amt_re = re.compile(str(hdr_pats.get("amount", r"(?i)amount|total")))

        rules: list[tuple[re.Pattern[str], str, bool]] = []
        for rule in self.line_items_spec.get("charge_type_rules") or []:
            rules.append(
                (
                    re.compile(str(rule["pattern"])),
                    str(rule["charge_type"]),
                    bool(rule.get("gst_applicable", True)),
                )
            )

        items: list[dict[str, Any]] = []
        for table in tables:
            if len(table) < 2:
                continue
            header = [str(c or "").strip() for c in table[0]]
            desc_idx = next((i for i, h in enumerate(header) if desc_re.search(h)), None)
            amt_idx = next((i for i, h in enumerate(header) if amt_re.search(h)), None)
            qty_idx = next((i for i, h in enumerate(header) if qty_re.search(h)), None)
            if desc_idx is None or amt_idx is None:
                continue

            for row in table[1:]:
                if len(row) <= max(desc_idx, amt_idx):
                    continue
                desc = str(row[desc_idx] or "").strip()
                amt_raw = str(row[amt_idx] or "").strip()
                if not desc or not amt_raw:
                    continue
                if not re.search(r"\d+\.\d{2}", amt_raw):
                    continue
                try:
                    amt_cents = decimal_to_int64_cents(amt_raw)
                except ValueError:
                    continue

                qty_val: float | None = None
                unit_val: str | None = None
                if qty_idx is not None and qty_idx < len(row) and row[qty_idx]:
                    q_m = re.search(
                        r"(\d+(?:\.\d+)?)\s*(kWh|MJ|kL|L|GB|days)?", str(row[qty_idx]), re.I
                    )
                    if q_m:
                        qty_val = float(Decimal(q_m.group(1)))
                        unit_val = q_m.group(2)

                charge_type = "other"
                gst_app: bool | None = None
                for pat, ctype, g_flag in rules:
                    if pat.search(desc):
                        charge_type = ctype
                        gst_app = g_flag
                        break

                items.append(
                    {
                        "description": desc[:300],
                        "charge_type": charge_type,
                        "quantity": qty_val,
                        "unit": unit_val,
                        "amount_cents": amt_cents,
                        "gst_applicable": gst_app,
                        "allocation_mode": "house_split",
                    }
                )
        return items or None

    def extract(
        self,
        raw_text: str,
        *,
        tables: list[list[list[str | None]]] | None = None,
    ) -> dict[str, Any] | None:
        """Run deterministic regex extraction against normalized text. Returns None if required fields miss."""
        text = normalize_nbsp(raw_text)
        result: dict[str, Any] = {
            "schema_version": "1.0.0",
            "vendor_name": self.vendor_name,
            "category": self.category,
            "currency": self.currency,
            "payment_method": self.default_payment_method,
            "extraction_tier": "template",
            "confidence_score": 1.0,
            "validation_status": "PASS",
            "tax_rate_bps": self.tax_rate_bps,
            "payment_refs": {},
            "utility_identifiers": {},
            "source_metadata": {"template_id": self.template_id, "ocr_engine": "none"},
        }

        for fname, fspec in self.fields_spec.items():
            if "ordered_rules" in fspec:
                matched_rule_val = fspec.get("default")
                for pat, val in self.compiled_ordered_rules.get(fname, []):
                    if pat.search(text):
                        matched_rule_val = val
                        break
                _set_nested(result, fname, matched_rule_val)
                continue

            if "static_value" in fspec:
                dep = fspec.get("emit_only_if_present")
                if not dep or _get_nested(result, str(dep)) is not None:
                    _set_nested(result, fname, fspec["static_value"])
                continue

            field_pat = self.compiled_fields.get(fname)
            if field_pat is None:
                continue

            m = field_pat.search(text)
            if m is None:
                null_pat = self.compiled_nullable.get(fname)
                if null_pat is not None and null_pat.search(text):
                    _set_nested(result, fname, None)
                    continue
                if fspec.get("required"):
                    return None
                if "default" in fspec:
                    _set_nested(result, fname, fspec["default"])
                continue

            steps = [str(s) for s in (fspec.get("postprocess") or [])]

            if "target_groups" in fspec:
                t_groups: dict[str, int] = dict(fspec["target_groups"])
                for target_key, grp_idx in t_groups.items():
                    raw_grp = m.group(int(grp_idx))
                    parsed = self._apply_postprocess(raw_grp, steps)
                    _set_nested(result, target_key, parsed)
                continue

            grp_idx = int(fspec.get("group", 1))
            raw_capture = m.group(grp_idx)
            neg_pat = self.compiled_negate_label.get(fname)
            force_neg = bool(neg_pat is not None and neg_pat.search(m.group(0)))

            parsed_val = self._apply_postprocess(raw_capture, steps, force_negative=force_neg)
            if "value_map" in fspec and isinstance(parsed_val, str):
                vmap: dict[str, Any] = dict(fspec["value_map"])
                parsed_val = vmap.get(parsed_val.lower(), fspec.get("default", parsed_val))

            val_pat = self.compiled_validate.get(fname)
            if (
                val_pat is not None
                and isinstance(parsed_val, str)
                and not val_pat.fullmatch(parsed_val)
            ):
                if fspec.get("required"):
                    return None
                continue

            _set_nested(result, fname, parsed_val)

        # Ensure required nullable keys exist on ExtractedBill
        for nullable_key in ("due_date", "period_start", "period_end"):
            if nullable_key not in result:
                result[nullable_key] = None

        if "usage" in result and isinstance(result["usage"], dict):
            if "quantity" not in result["usage"] or "unit" not in result["usage"]:
                result["usage"] = None
        else:
            result["usage"] = None

        if not result.get("utility_identifiers"):
            result["utility_identifiers"] = None

        if tables:
            items = self._extract_line_items(tables)
            if items:
                result["line_items"] = items

        result["is_credit_note"] = int(result.get("total_amount_due_cents", 0)) < 0
        return result


class VendorTemplateRegistry:
    """In-memory compiled YAML vendor template registry."""

    def __init__(self, templates: list[CompiledVendorTemplate] | None = None) -> None:
        self.templates: list[CompiledVendorTemplate] = templates or []

    @classmethod
    def load_from_paths(cls, extra_dir: Path | None = None) -> VendorTemplateRegistry:
        loaded: list[CompiledVendorTemplate] = []
        seen_ids: set[str] = set()

        def _load_file(path: Path, *, allow_canonical: bool = False) -> None:
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and "template_id" in raw:
                    tmpl = CompiledVendorTemplate.from_yaml_dict(
                        raw, allow_canonical_features=allow_canonical
                    )
                    if tmpl.template_id not in seen_ids:
                        seen_ids.add(tmpl.template_id)
                        loaded.append(tmpl)
            except Exception as exc:
                logger.warning("Skipping invalid vendor template %s: %s", path, exc)

        if extra_dir is not None and extra_dir.is_dir():
            for p in sorted(extra_dir.glob("*.y*ml")):
                _load_file(p, allow_canonical=False)
        if DEFAULT_TEMPLATE_PATH.is_file():
            _load_file(DEFAULT_TEMPLATE_PATH, allow_canonical=True)

        return cls(loaded)

    def extract(
        self,
        raw_text: str,
        *,
        tables: list[list[list[str | None]]] | None = None,
        from_domain: str | None = None,
        subject: str | None = None,
        filename: str | None = None,
    ) -> dict[str, Any] | None:
        for tmpl in self.templates:
            if tmpl.matches(
                raw_text,
                from_domain=from_domain,
                subject=subject,
                filename=filename,
            ):
                extracted = tmpl.extract(raw_text, tables=tables)
                if extracted is not None:
                    return extracted
        return None
