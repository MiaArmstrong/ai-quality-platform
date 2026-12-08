"""Load and validate the review-finding ledger (JSONL, one record per line).

Validation rules beyond the JSON schema (.agents/schemas/review-finding.v1.schema.json):
- every non-blank line must be a JSON object;
- finding_ref is unique across finding records;
- duplicate_of must equal the finding_ref of an EARLIER finding line.
An empty ledger (zero records) is valid. Errors name the 1-based line number.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LEDGER = ROOT / "docs/metrics/review-findings.v1.jsonl"
DEFAULT_SCHEMA = ROOT / ".agents/schemas/review-finding.v1.schema.json"


def read_ledger(path: Path, schema: dict[str, Any] | None = None) -> tuple[list[tuple[int, dict[str, Any]]], list[str]]:
    """Return ([(line_number, record)], errors). Records are only those that passed all checks."""
    if schema is None:
        schema = json.loads(DEFAULT_SCHEMA.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    records: list[tuple[int, dict[str, Any]]] = []
    errors: list[str] = []
    seen_refs: dict[str, int] = {}
    label = path.name
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError as exc:
            errors.append(f"{label}:{number}: invalid JSON: {exc.msg}")
            continue
        if not isinstance(record, dict):
            errors.append(f"{label}:{number}: record must be a JSON object")
            continue
        schema_errors = sorted(validator.iter_errors(record), key=lambda item: list(item.path))
        for error in schema_errors:
            where = ".".join(str(part) for part in error.path) or "<record>"
            errors.append(f"{label}:{number}: {where}: {error.message}")
        if schema_errors:
            continue
        if record["record_type"] == "finding":
            ref = record["finding_ref"]
            if ref in seen_refs:
                errors.append(f"{label}:{number}: duplicate finding_ref {ref!r} (first seen on line {seen_refs[ref]})")
                continue
            target = record.get("duplicate_of")
            if target is not None and target not in seen_refs:
                errors.append(f"{label}:{number}: duplicate_of {target!r} does not match an earlier finding_ref")
                continue
            seen_refs[ref] = number
        records.append((number, record))
    return records, errors


def validate_ledger(path: Path, schema: dict[str, Any] | None = None) -> list[str]:
    return read_ledger(path, schema)[1]
