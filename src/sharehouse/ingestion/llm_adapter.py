"""Stage 3B LAN Ollama / llama.cpp & Stage 3C Opt-In Cloud LLM Adapters."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError

from sharehouse.ingestion.pii_gateway import (
    PiiRedactionAbortError,
    build_redacted_wire_schema,
    redact_and_verify_for_cloud,
    rehydrate_extracted_bill,
)
from sharehouse.schemas.bills import ExtractedBill
from sharehouse.security.audit import AuditLogger

logger = logging.getLogger(__name__)

BILL_SCHEMA_PATH = Path(__file__).resolve().parents[3] / "specs" / "bill-extraction.schema.json"

_SYSTEM_PROMPT = (
    "Extract the household utility bill into strict JSON conforming to the provided JSON Schema. "
    "All monetary fields (*_cents) MUST be integer minor currency units (no floats). "
    "Dates MUST be ISO YYYY-MM-DD. Preserve any redacted placeholder tokens verbatim."
)


def load_strict_bill_schema() -> dict[str, Any]:
    return dict(json.loads(BILL_SCHEMA_PATH.read_text(encoding="utf-8")))


def _validate_strict_extracted_bill(payload: dict[str, Any]) -> ExtractedBill:
    strict_schema = load_strict_bill_schema()
    validator = Draft202012Validator(strict_schema, format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.path))
    if errors:
        raise ValueError(f"JSON Schema validation failed: {errors[0].message}")
    return ExtractedBill.model_validate(payload)


async def extract_with_local_llm(
    raw_text: str,
    *,
    endpoint_url: str,
    model: str = "qwen2.5:7b-instruct",
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any] | None:
    """Stage 3B: LAN Ollama / llama.cpp structured output with 1 validation-feedback retry."""
    strict_schema = load_strict_bill_schema()
    url = f"{endpoint_url.rstrip('/')}/api/chat"
    messages: list[dict[str, str]] = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": raw_text},
    ]

    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=45.0)
    try:
        for attempt in range(2):
            resp = await client.post(
                url,
                json={
                    "model": model,
                    "messages": messages,
                    "format": strict_schema,
                    "stream": False,
                    "options": {"temperature": 0},
                },
            )
            resp.raise_for_status()
            body = resp.json()
            content = body.get("message", {}).get("content") or body.get("response") or ""
            try:
                parsed = json.loads(content) if isinstance(content, str) else content
                if not isinstance(parsed, dict):
                    raise ValueError("LLM output was not a JSON object")
                parsed["extraction_tier"] = "local_llm"
                _validate_strict_extracted_bill(parsed)
                return parsed
            except (ValueError, ValidationError, json.JSONDecodeError) as exc:
                if attempt == 0:
                    messages.append({"role": "assistant", "content": str(content)})
                    messages.append(
                        {
                            "role": "user",
                            "content": f"Validation error: {exc}. Fix and return valid JSON only.",
                        }
                    )
                    continue
                return None
    finally:
        if own_client:
            await client.aclose()
    return None


async def extract_with_cloud_llm(
    raw_text: str,
    *,
    conn: sqlite3.Connection,
    provider: str,
    model: str,
    api_key: str,
    endpoint_url: str | None = None,
    audit: AuditLogger | None = None,
    bill_id: str = "pending_cloud_extract",
    http_client: httpx.AsyncClient | None = None,
    require_opt_in: bool = True,
) -> dict[str, Any] | None:
    """Stage 3C: Opt-in Cloud LLM strictly gated behind Fail-Closed PII Gateway + leak scan."""
    if require_opt_in:
        row = conn.execute(
            "SELECT cloud_llm_enabled FROM house_settings WHERE house_id = 'default';"
        ).fetchone()
        if row is None or int(row["cloud_llm_enabled"]) != 1:
            return None

    # Mandatory fail-closed PII redaction + independent residual leak scan BEFORE any TLS socket
    session = redact_and_verify_for_cloud(
        raw_text,
        conn=conn,
        audit=audit,
        bill_id=bill_id,
    )

    try:
        strict_schema = load_strict_bill_schema()
        wire_schema = build_redacted_wire_schema(strict_schema, session.nonce)

        t0 = time.monotonic()
        own_client = http_client is None
        client = http_client or httpx.AsyncClient(timeout=45.0)
        try:
            prov = provider.lower()
            if prov in {"openai", "zdr", "openai_compatible"}:
                base = (endpoint_url or "https://api.openai.com/v1").rstrip("/")
                resp = await client.post(
                    f"{base}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": model,
                        "temperature": 0,
                        "messages": [
                            {"role": "system", "content": _SYSTEM_PROMPT},
                            {"role": "user", "content": session.redacted_text},
                        ],
                        "response_format": {
                            "type": "json_schema",
                            "json_schema": {
                                "name": "ExtractedBillRedacted",
                                "strict": True,
                                "schema": wire_schema,
                            },
                        },
                    },
                )
                resp.raise_for_status()
                r_json = resp.json()
                raw_content = r_json["choices"][0]["message"]["content"]
                usage_meta = r_json.get("usage", {})
            elif prov == "anthropic":
                base = (endpoint_url or "https://api.anthropic.com/v1").rstrip("/")
                resp = await client.post(
                    f"{base}/messages",
                    headers={
                        "x-api-key": api_key,
                        "anthropic-version": "2023-06-01",
                    },
                    json={
                        "model": model,
                        "max_tokens": 2048,
                        "system": _SYSTEM_PROMPT,
                        "messages": [{"role": "user", "content": session.redacted_text}],
                        "tools": [
                            {
                                "name": "emit_extracted_bill",
                                "description": "Emit extracted bill JSON",
                                "input_schema": wire_schema,
                            }
                        ],
                        "tool_choice": {"type": "tool", "name": "emit_extracted_bill"},
                    },
                )
                resp.raise_for_status()
                r_json = resp.json()
                tool_block: dict[str, Any] = next(
                    (b for b in r_json.get("content", []) if b.get("type") == "tool_use"),
                    {},
                )
                raw_content = tool_block.get("input", {})
                usage_meta = r_json.get("usage", {})
            elif prov == "gemini":
                base = (endpoint_url or "https://generativelanguage.googleapis.com/v1beta").rstrip(
                    "/"
                )
                resp = await client.post(
                    f"{base}/models/{model}:generateContent",
                    headers={"x-goog-api-key": api_key},
                    json={
                        "systemInstruction": {"parts": [{"text": _SYSTEM_PROMPT}]},
                        "contents": [{"parts": [{"text": session.redacted_text}]}],
                        "generationConfig": {
                            "temperature": 0,
                            "responseMimeType": "application/json",
                            "responseSchema": wire_schema,
                        },
                    },
                )
                resp.raise_for_status()
                r_json = resp.json()
                raw_content = r_json["candidates"][0]["content"]["parts"][0]["text"]
                usage_meta = r_json.get("usageMetadata", {})
            else:
                raise ValueError(f"Unsupported cloud LLM provider: {provider!r}")
        finally:
            if own_client:
                await client.aclose()

        parsed_wire = json.loads(raw_content) if isinstance(raw_content, str) else raw_content
        if not isinstance(parsed_wire, dict):
            raise ValueError("Cloud LLM output was not a JSON object")

        rehydrated = rehydrate_extracted_bill(parsed_wire, session.token_map)
        rehydrated["extraction_tier"] = "cloud_llm"

        schema_valid = False
        try:
            _validate_strict_extracted_bill(rehydrated)
            schema_valid = True
        except (ValueError, ValidationError):
            schema_valid = False
            raise
        finally:
            latency_ms = int((time.monotonic() - t0) * 1000)
            logger.info(
                "Cloud LLM request_id=%s provider=%s model=%s prompt_tokens=%s completion_tokens=%s latency_ms=%d schema_valid=%s",
                bill_id,
                provider,
                model,
                usage_meta.get("prompt_tokens") or usage_meta.get("input_tokens") or 0,
                usage_meta.get("completion_tokens") or usage_meta.get("output_tokens") or 0,
                latency_ms,
                schema_valid,
            )

        return rehydrated
    except PiiRedactionAbortError:
        raise
    finally:
        session.clear()
