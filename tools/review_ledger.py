"""Load and validate the review-finding ledger (JSONL, one record per line).

Validation rules beyond the JSON schema (.agents/schemas/review-finding.v1.schema.json):
- every non-blank line must be a JSON object;
- finding_ref is unique across finding records;
- duplicate_of must equal the finding_ref of an EARLIER finding line;
- a `decision` record's finding_ref must match a finding on an EARLIER line;
- decided_at / recorded_at must be ISO-8601 date-times with a timezone offset
  (checked explicitly: jsonschema's "format" needs an optional package that is
  not a repository dependency).
The effective outcome of a finding is the latest decision (line order) for its
finding_ref, else the finding's own outcome/outcome_status (see effective_findings).
An empty ledger (zero records) is valid. Errors name the 1-based line number.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LEDGER = ROOT / "docs/metrics/review-findings.v1.jsonl"
DEFAULT_SCHEMA = ROOT / ".agents/schemas/review-finding.v1.schema.json"


def _valid_timestamp(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def effective_findings(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Findings with outcome/status replaced by the latest decision (records in line order)."""
    findings = {r["finding_ref"]: dict(r) for r in records if r["record_type"] == "finding"}
    for record in records:
        if record["record_type"] == "decision" and record["finding_ref"] in findings:
            target = findings[record["finding_ref"]]
            target["outcome"] = record["outcome"]
            target["outcome_status"] = record["outcome_status"]
            for key in ("deferred_issue", "duplicate_of"):
                target.pop(key, None)
                if key in record:
                    target[key] = record[key]
    return list(findings.values())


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
        stamp_errors = [
            f"{label}:{number}: {key}: {record[key]!r} is not an ISO-8601 date-time with a timezone offset"
            for key in ("decided_at", "recorded_at")
            if key in record and not _valid_timestamp(record[key])
        ]
        errors.extend(stamp_errors)
        if schema_errors or stamp_errors:
            continue
        if record["record_type"] == "decision":
            if record["finding_ref"] not in seen_refs:
                errors.append(f"{label}:{number}: decision finding_ref {record['finding_ref']!r} does not match a finding on an earlier line")
                continue
            target = record.get("duplicate_of")
            if target is not None and target not in seen_refs:
                errors.append(f"{label}:{number}: duplicate_of {target!r} does not match an earlier finding_ref")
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
