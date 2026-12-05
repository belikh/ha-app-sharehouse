"""Linear-time non-backtracking regex bank transaction rules engine & dry-run preview."""

from __future__ import annotations

import importlib
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

_re_const: Any
_re_parser: Any
try:
    _re_const = importlib.import_module("re._constants")
    _re_parser = importlib.import_module("re._parser")
except ImportError:  # pragma: no cover
    _re_const = importlib.import_module("sre_constants")
    _re_parser = importlib.import_module("sre_parse")

MAX_RULE_REGEX_LENGTH = 256


class UnsafeRegexError(ValueError):
    """Raised when a bank_transaction_rules regex is invalid or potentially ReDoS-vulnerable."""


@dataclass(frozen=True)
class RuleExecutionSummary:
    evaluated_count: int
    matched_count: int
    promoted_count: int
    dismissed_count: int


def validate_linear_time_regex(pattern: str) -> re.Pattern[str]:
    """Validate regex length <= 256 and reject catastrophic backtracking constructs via AST.

    Rejects:
      - backreferences (\\1..\\9, (?P=...), conditional grouprefs)
      - lookarounds ((?=...), (?!...), (?<=...), (?<!...))
      - nested quantifiers such as ((a)+)+, (a+){2,}, (a*)*, (.*)*
      - quantified alternations such as (a|a)+, (a|aa)+$, ([a-z]|a)+$
    """
    if not pattern or len(pattern) > MAX_RULE_REGEX_LENGTH:
        raise UnsafeRegexError(f"match_regex must be 1..{MAX_RULE_REGEX_LENGTH} characters")

    try:
        parsed = _re_parser.parse(pattern)
    except re.error as exc:
        raise UnsafeRegexError(f"Invalid regex pattern: {exc}") from exc

    _reject_quantified_group_alternation(pattern)
    _walk_regex_ast(parsed, in_repeat=False)

    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise UnsafeRegexError(f"Invalid regex pattern: {exc}") from exc


def _reject_quantified_group_alternation(pattern: str) -> None:
    """Reject any group containing unescaped alternation `|` that is itself quantified.

    Catches single-character branch alternations like `([a-z]|a)+$` which Python's
    `re._parser` collapses into a character class `IN` before AST traversal.
    """
    group_has_alt: list[bool] = []
    in_char_class = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue
        if ch == "[":
            in_char_class = True
            i += 1
            continue
        if ch == "(":
            group_has_alt.append(False)
            i += 1
            continue
        if ch == "|":
            if group_has_alt:
                group_has_alt[-1] = True
            i += 1
            continue
        if ch == ")":
            has_alt = group_has_alt.pop() if group_has_alt else False
            next_i = i + 1
            is_quantified = False
            if next_i < n and pattern[next_i] in "*+?":
                is_quantified = True
            elif next_i < n and pattern[next_i] == "{":
                close_brace = pattern.find("}", next_i + 1)
                if close_brace != -1 and re.fullmatch(
                    r"\d+(?:,\d*)?", pattern[next_i + 1 : close_brace]
                ):
                    is_quantified = True
            if has_alt and is_quantified:
                raise UnsafeRegexError(
                    "Quantified alternations (potential ReDoS backtracking) are forbidden"
                )
            if has_alt and group_has_alt:
                group_has_alt[-1] = True
            i += 1
            continue
        i += 1


def _walk_regex_ast(nodes: Any, *, in_repeat: bool = False) -> None:
    """Inspect parsed regex AST to guarantee non-exponential linear matching behavior."""
    for op, av in nodes:
        if op in (
            _re_const.ASSERT,
            _re_const.ASSERT_NOT,
            _re_const.GROUPREF,
            _re_const.GROUPREF_EXISTS,
            _re_const.GROUPREF_IGNORE,
        ):
            raise UnsafeRegexError(
                "Backreferences and lookarounds are not permitted in linear-time bank rules"
            )
        if op in (
            _re_const.MAX_REPEAT,
            _re_const.MIN_REPEAT,
            getattr(_re_const, "POSSESSIVE_REPEAT", _re_const.MAX_REPEAT),
        ):
            if in_repeat:
                raise UnsafeRegexError(
                    "Nested quantifiers (potential ReDoS backtracking) are forbidden"
                )
            _walk_regex_ast(av[2], in_repeat=True)
        elif op == _re_const.BRANCH:
            if in_repeat:
                raise UnsafeRegexError(
                    "Quantified alternations (potential ReDoS backtracking) are forbidden"
                )
            for branch in av[1]:
                _walk_regex_ast(branch, in_repeat=in_repeat)
        elif op == _re_const.SUBPATTERN:
            _walk_regex_ast(av[-1], in_repeat=in_repeat)


def _row_matches_rule(
    row: sqlite3.Row,
    rule: sqlite3.Row,
    compiled: re.Pattern[str],
) -> bool:
    if rule["match_account_id"] is not None and str(row["account_id"]) != str(
        rule["match_account_id"]
    ):
        return False
    if rule["match_direction"] is not None and str(row["direction"]) != str(
        rule["match_direction"]
    ):
        return False
    amount_cents = int(row["amount_cents"])
    if rule["min_amount_cents"] is not None and amount_cents < int(rule["min_amount_cents"]):
        return False
    if rule["max_amount_cents"] is not None and amount_cents > int(rule["max_amount_cents"]):
        return False

    haystack = " ".join(
        str(x)
        for x in (
            row["counterparty_name"],
            row["description"],
            row["osko_reference"],
        )
        if x
    )
    return compiled.search(haystack) is not None


def dry_run_rule(
    conn: sqlite3.Connection,
    *,
    rule_id: str,
    owner_resident_id: str,
) -> list[str]:
    """Return matching event_ids for an owner's rule without mutating any DB state."""
    rule = conn.execute(
        """
        SELECT * FROM bank_transaction_rules
        WHERE id = ? AND owner_resident_id = ?;
        """,
        (rule_id, owner_resident_id),
    ).fetchone()
    if rule is None:
        raise KeyError(f"Rule {rule_id!r} not found")

    compiled = validate_linear_time_regex(str(rule["match_regex"]))
    rows = conn.execute(
        """
        SELECT bt.event_id, bt.account_id, bt.direction, bt.amount_cents,
               bt.counterparty_name, bt.description, bt.osko_reference
        FROM bank_transactions bt
        JOIN bank_accounts ba ON ba.id = bt.account_id
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE bc.connection_owner_id = ?
          AND bt.visibility_scope = 'PRIVATE_QUARANTINE'
          AND bt.reconciliation_status NOT IN ('DISMISSED_PRIVATE', 'SUPERSEDED_NOOP')
          AND bt.status != 'DELETED'
        ORDER BY bt.occurred_at DESC, bt.event_id ASC;
        """,
        (owner_resident_id,),
    ).fetchall()

    return [str(r["event_id"]) for r in rows if _row_matches_rule(r, rule, compiled)]


def apply_rules_for_owner(
    conn: sqlite3.Connection,
    *,
    owner_resident_id: str,
    account_id: str | None = None,
    target_event_ids: list[str] | None = None,
    now_iso: str | None = None,
) -> RuleExecutionSummary:
    """Execute active priority-ordered rules on authoritative quarantined transactions."""
    ts_now = now_iso or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    rules = conn.execute(
        """
        SELECT * FROM bank_transaction_rules
        WHERE owner_resident_id = ? AND is_active = 1
        ORDER BY priority ASC, created_at ASC, id ASC;
        """,
        (owner_resident_id,),
    ).fetchall()
    if not rules:
        return RuleExecutionSummary(0, 0, 0, 0)

    compiled_rules = [
        (rule, validate_linear_time_regex(str(rule["match_regex"]))) for rule in rules
    ]

    clauses = [
        "bc.connection_owner_id = ?",
        "bt.visibility_scope = 'PRIVATE_QUARANTINE'",
        "bt.reconciliation_status NOT IN ('DISMISSED_PRIVATE', 'SUPERSEDED_NOOP')",
        "bt.status != 'DELETED'",
    ]
    params: list[Any] = [owner_resident_id]
    if account_id is not None:
        clauses.append("bt.account_id = ?")
        params.append(account_id)
    if target_event_ids is not None:
        if not target_event_ids:
            return RuleExecutionSummary(0, 0, 0, 0)
        placeholders = ",".join("?" for _ in target_event_ids)
        clauses.append(f"bt.event_id IN ({placeholders})")
        params.extend(target_event_ids)

    rows = conn.execute(
        f"""
        SELECT bt.event_id, bt.account_id, bt.direction, bt.amount_cents,
               bt.trust_level, bt.counterparty_name, bt.description, bt.osko_reference
        FROM bank_transactions bt
        JOIN bank_accounts ba ON ba.id = bt.account_id
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE {" AND ".join(clauses)}
        ORDER BY bt.occurred_at DESC, bt.event_id ASC;
        """,
        tuple(params),
    ).fetchall()

    evaluated = len(rows)
    matched = 0
    promoted = 0
    dismissed = 0

    for tx in rows:
        event_id = str(tx["event_id"])
        trust_level = str(tx["trust_level"])
        for rule, compiled in compiled_rules:
            if not _row_matches_rule(tx, rule, compiled):
                continue
            matched += 1
            action_type = str(rule["action_type"])
            if action_type == "auto_promote_shared":
                # Only authoritative_api / authoritative_file may auto-promote to SHARED_HOUSE
                if trust_level in {"authoritative_api", "authoritative_file"}:
                    conn.execute(
                        """
                        UPDATE bank_transactions
                           SET visibility_scope = 'SHARED_HOUSE',
                               promoted_by_resident_id = ?,
                               promoted_at = ?,
                               updated_at = ?
                         WHERE event_id = ?;
                        """,
                        (owner_resident_id, ts_now, ts_now, event_id),
                    )
                    promoted += 1
            elif action_type == "auto_dismiss_private":
                conn.execute(
                    """
                    UPDATE bank_transactions
                       SET visibility_scope = 'PRIVATE_QUARANTINE',
                           reconciliation_status = 'DISMISSED_PRIVATE',
                           updated_at = ?
                     WHERE event_id = ?;
                    """,
                    (ts_now, event_id),
                )
                dismissed += 1
            elif action_type == "tag_vendor":
                vendor_id = rule["target_vendor_id"]
                if vendor_id and trust_level in {"authoritative_api", "authoritative_file"}:
                    reason = f"Rule {rule['id']} tagged vendor {vendor_id}"
                    dup_link = conn.execute(
                        """
                        SELECT 1 FROM reconciliation_links
                        WHERE bank_tx_event_id = ?
                          AND link_type = 'BILL_SETTLEMENT'
                          AND match_status IN ('PROPOSED_HITL', 'AUTO_MATCHED', 'CONFIRMED')
                          AND match_reason = ?
                        LIMIT 1;
                        """,
                        (event_id, reason),
                    ).fetchone()
                    if dup_link is None:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO reconciliation_links (
                                id, bank_tx_event_id, link_type, resident_id,
                                matched_amount_cents, match_confidence, match_status,
                                match_reason, created_at, updated_at
                            ) VALUES (?, ?, 'BILL_SETTLEMENT', NULL, ?, 0.85, 'PROPOSED_HITL', ?, ?, ?);
                            """,
                            (
                                f"rl_{uuid.uuid4().hex}",
                                event_id,
                                int(tx["amount_cents"]),
                                reason,
                                ts_now,
                                ts_now,
                            ),
                        )
                    conn.execute(
                        """
                        UPDATE bank_transactions
                           SET reconciliation_status = 'MATCHED_HITL',
                               updated_at = ?
                         WHERE event_id = ? AND reconciliation_status = 'UNMATCHED';
                        """,
                        (ts_now, event_id),
                    )
            elif action_type == "tag_resident":
                resident_id = rule["target_resident_id"]
                if resident_id and trust_level in {"authoritative_api", "authoritative_file"}:
                    reason = f"Rule {rule['id']} tagged resident {resident_id}"
                    dup_link = conn.execute(
                        """
                        SELECT 1 FROM reconciliation_links
                        WHERE bank_tx_event_id = ?
                          AND link_type = 'RESIDENT_INFLOW'
                          AND resident_id = ?
                          AND match_status IN ('PROPOSED_HITL', 'AUTO_MATCHED', 'CONFIRMED')
                        LIMIT 1;
                        """,
                        (event_id, str(resident_id)),
                    ).fetchone()
                    if dup_link is None:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO reconciliation_links (
                                id, bank_tx_event_id, link_type, resident_id,
                                matched_amount_cents, match_confidence, match_status,
                                match_reason, created_at, updated_at
                            ) VALUES (?, ?, 'RESIDENT_INFLOW', ?, ?, 0.85, 'PROPOSED_HITL', ?, ?, ?);
                            """,
                            (
                                f"rl_{uuid.uuid4().hex}",
                                event_id,
                                str(resident_id),
                                int(tx["amount_cents"]),
                                reason,
                                ts_now,
                                ts_now,
                            ),
                        )
                    conn.execute(
                        """
                        UPDATE bank_transactions
                           SET reconciliation_status = 'MATCHED_HITL',
                               updated_at = ?
                         WHERE event_id = ? AND reconciliation_status = 'UNMATCHED';
                        """,
                        (ts_now, event_id),
                    )
            break

    return RuleExecutionSummary(
        evaluated_count=evaluated,
        matched_count=matched,
        promoted_count=promoted,
        dismissed_count=dismissed,
    )
