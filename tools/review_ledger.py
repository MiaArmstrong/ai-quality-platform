"""Load and validate the review-finding ledger (JSONL, one record per line).

Validation rules beyond the JSON schema (.agents/schemas/review-finding.v1.schema.json):
- every non-blank line must be a JSON object;
- finding_ref is unique across finding records;
- duplicate_of must equal the finding_ref of an EARLIER finding line;
- a `decision` record's finding_ref must match a finding on an EARLIER line;
- decided_at / recorded_at must be RFC 3339 date-times (timezone required)
  (checked explicitly: jsonschema's "format" needs an optional package that is
  not a repository dependency).
duplicate_of may not reference the record's own finding_ref, and effective duplicate
links may not form a cycle. Effective outcome rules: see effective_findings.
An empty ledger (zero records) is valid. Errors name the 1-based line number.

Model and effort (issue #75). Findings on a line after the legacy cut-over must also pass
.agents/schemas/review-finding.v2.schema.json and the token rules in `token_problem`:
`model` and `effort` are required strings. A model must start with a letter, contain a
digit, and have no placeholder-word part (unknown, null, none, na, tbd, todo, default,
latest, auto; a trailing v?digits suffix is ignored, so `unknown1`, `unknownv2` and `tbd_2` fail). The exact
literal `unknown` is the one "not knowable" value: any reviewer's `effort`, and the `model`
of `codex` and `other` only. A new `other` finding needs a `reviewer_detail`. Legacy lines
(1 to LEGACY_LINES) keep their null/absent/bare values and are guarded by a pinned SHA-256
of those lines, so inserting, editing, deleting or reordering inside them is an error. The
cut-over applies by default to the committed ledger path and to any file whose first
LEGACY_LINES lines hash to the pinned digest; other files have no cut-over unless one is
passed. "New" is decided by line position only, never by a field of the record. Line
numbers come from `str.splitlines()`, which also splits on U+2028, U+0085 and form feed
(JSON allows these unescaped inside strings), so they can differ from git or editors.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LEDGER = ROOT / "docs/metrics/review-findings.v1.jsonl"
DEFAULT_SCHEMA = ROOT / ".agents/schemas/review-finding.v1.schema.json"
DEFAULT_OVERLAY_SCHEMA = ROOT / ".agents/schemas/review-finding.v2.schema.json"

LEGACY_LINES = 70
# SHA-256 of ledger lines 1-70 (splitlines, joined with "\n"). Changing a legacy line on purpose
# means editing this constant, which is visible in review.
LEGACY_PREFIX_SHA256 = "8f7d410bcef1009a666edc74889c44c8e797da0d21b7520d1d21e78394237019"

# Words that stand in for "no model". Checked on each part after stripping a trailing version suffix (v?digits).
PLACEHOLDER_WORDS = frozenset({"unknown", "null", "none", "na", "tbd", "todo", "default", "latest", "auto"})
UNKNOWN = "unknown"
_TOKEN_SHAPE = re.compile(r"[a-z][a-z0-9._:/+-]{0,99}", re.ASCII)
_TOKEN_SEPARATORS = re.compile(r"[-._:/+]")
_VERSION_SUFFIX = re.compile(r"v?[0-9]+$")


@dataclass(frozen=True)
class Cutover:
    """Where "new" findings start. `lines` None: every line is legacy. `prefix_sha256` None: no digest."""

    lines: int | None
    prefix_sha256: str | None = None


REPO_CUTOVER = Cutover(LEGACY_LINES, LEGACY_PREFIX_SHA256)
NO_CUTOVER = Cutover(None, None)


def prefix_digest(lines: list[str], count: int) -> str:
    return hashlib.sha256("\n".join(lines[:count]).encode("utf-8")).hexdigest()


def default_cutover(path: Path, lines: list[str]) -> Cutover:
    """The committed ledger path, or any file whose first LEGACY_LINES lines match the pin."""
    if path.resolve() == DEFAULT_LEDGER.resolve():
        return REPO_CUTOVER
    if len(lines) >= LEGACY_LINES and prefix_digest(lines, LEGACY_LINES) == LEGACY_PREFIX_SHA256:
        return REPO_CUTOVER
    return NO_CUTOVER


def token_problem(value: Any, *, need_digit: bool, allow_unknown: bool) -> str | None:
    """Why `value` is not an acceptable model/effort token for a new finding, or None."""
    if not isinstance(value, str):
        return "must be a string"
    if value == UNKNOWN:
        return None if allow_unknown else f"{UNKNOWN!r} is not allowed here; record the exact value"
    if not _TOKEN_SHAPE.fullmatch(value):
        return f"{value!r} must be 1-100 chars, start with a lowercase letter and use only a-z 0-9 . _ : / + -"
    parts = _TOKEN_SEPARATORS.split(value)
    words = [_VERSION_SUFFIX.sub("", part) for part in parts + ["".join(parts)]]
    if any(word in PLACEHOLDER_WORDS for word in words):
        return f"{value!r} contains a placeholder word"
    if need_digit and not any(ch.isdigit() for ch in value):
        return f"{value!r} has no version digit; record the exact model id"
    return None


def _new_finding_errors(label: str, number: int, record: dict[str, Any], overlay: Draft202012Validator) -> list[str]:
    schema_errors = sorted(overlay.iter_errors(record), key=lambda item: list(item.path))
    errors = [
        f"{label}:{number}: {'.'.join(str(part) for part in error.path) or '<record>'}: {error.message}"
        for error in schema_errors
    ]
    failed_fields = {error.path[0] for error in schema_errors if error.path}
    if record.get("record_type") != "finding":
        return errors
    reviewer = record.get("reviewer")
    checks = (
        ("model", True, reviewer in ("codex", "other")),
        ("effort", False, True),
    )
    for field, need_digit, allow_unknown in checks:
        if field in record and field not in failed_fields:
            problem = token_problem(record[field], need_digit=need_digit, allow_unknown=allow_unknown)
            if problem:
                errors.append(f"{label}:{number}: {field}: {problem}")
    detail = record.get("reviewer_detail")
    if reviewer == "other" and isinstance(detail, str) and (not detail.strip() or detail != detail.strip()):
        errors.append(f"{label}:{number}: reviewer_detail: must be non-blank with no leading or trailing whitespace")
    return errors


_RFC3339 = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|z|[+-]\d{2}:\d{2})", re.ASCII
)


def _valid_timestamp(value: Any) -> bool:
    """Strict RFC 3339 date-time: regex for the shape, fromisoformat for the calendar/clock values."""
    if not isinstance(value, str) or not _RFC3339.fullmatch(value):
        return False
    text = value[:-1] + "+00:00" if value[-1] in "Zz" else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def effective_findings(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Findings with their effective outcome applied (records in line order).

    Effective outcome: the latest CONFIRMED decision if any; otherwise the latest
    decision; otherwise the finding's own outcome. A finding written CONFIRMED counts
    as confirmed. Once confirmed, only a later CONFIRMED decision changes it. A
    PROPOSED decision arriving after a confirmed outcome does not change it and is
    kept in the finding's `pending_proposals` list until a later CONFIRMED decision
    settles it. Line order, not decided_at, decides "latest".
    """
    findings = {
        r["finding_ref"]: dict(r, pending_proposals=[], _link_line=r.get("_line"))
        for r in records if r["record_type"] == "finding"
    }
    for record in records:
        if record["record_type"] != "decision" or record["finding_ref"] not in findings:
            continue
        target = findings[record["finding_ref"]]
        if record["outcome_status"] != "CONFIRMED" and target["outcome_status"] == "CONFIRMED":
            target["pending_proposals"].append(record)
            continue
        if record["outcome_status"] == "CONFIRMED":
            target["pending_proposals"] = []  # a human decision settles every earlier proposal
        target["outcome"] = record["outcome"]
        target["outcome_status"] = record["outcome_status"]
        for key in ("deferred_issue", "duplicate_of"):
            target.pop(key, None)  # clear links left by the replaced outcome
            if key in record:
                target[key] = record[key]
                target["_link_line"] = record.get("_line")  # line that set the current link
    return list(findings.values())


MAX_CYCLE_LINES_LISTED = 10


def _duplicate_cycles(records: list[dict[str, Any]], lines: dict[str, int]) -> list[tuple[int, list[int]]]:
    """Cycles among effective duplicate_of links, as (closing_line, sorted finding lines).

    `records` carry a `_line` key. The closing line is the last line, in file order,
    of the records whose links form the cycle (the finding or decision that set each link).
    """
    effective = {f["finding_ref"]: f for f in effective_findings(records)}
    links = {ref: f["duplicate_of"] for ref, f in effective.items() if f["outcome"] == "DUPLICATE" and "duplicate_of" in f}
    cycles: list[tuple[int, list[int]]] = []
    done: set[str] = set()
    for start in links:
        path: list[str] = []
        node: str | None = start
        while node in links and node not in done and node not in path:
            path.append(node)
            node = links[node]
        if node in path:
            cycle = path[path.index(node):]
            closing = max(effective[ref]["_link_line"] for ref in cycle)
            cycles.append((closing, sorted(lines[ref] for ref in cycle)))
        done.update(path)
    return cycles


def read_ledger(
    path: Path,
    schema: dict[str, Any] | None = None,
    *,
    cutover: Cutover | None = None,
    overlay_schema: dict[str, Any] | None = None,
) -> tuple[list[tuple[int, dict[str, Any]]], list[str]]:
    """Return ([(line_number, record)], errors). Records are only those that passed all checks.

    `cutover` None means default_cutover(path, ...): the rule for the committed ledger and any
    file carrying the pinned legacy prefix, none for other files.
    """
    if schema is None:
        schema = json.loads(DEFAULT_SCHEMA.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    all_lines = path.read_text(encoding="utf-8").splitlines()
    if cutover is None:
        cutover = default_cutover(path, all_lines)
    overlay = None
    if cutover.lines is not None:
        if overlay_schema is None:
            overlay_schema = json.loads(DEFAULT_OVERLAY_SCHEMA.read_text(encoding="utf-8"))
        overlay = Draft202012Validator(overlay_schema)
    records: list[tuple[int, dict[str, Any]]] = []
    errors: list[str] = []
    seen_refs: dict[str, int] = {}
    label = path.name
    if cutover.prefix_sha256 is not None:
        if cutover.lines is None or len(all_lines) < cutover.lines:
            errors.append(f"{label}:1: legacy prefix modified: fewer than {cutover.lines} lines")
        elif prefix_digest(all_lines, cutover.lines) != cutover.prefix_sha256:
            errors.append(f"{label}:1: legacy prefix modified: lines 1-{cutover.lines} no longer match the pinned digest")
    for number, raw in enumerate(all_lines, start=1):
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
            f"{label}:{number}: {key}: {record[key]!r} is not an RFC 3339 date-time"
            for key in ("decided_at", "recorded_at")
            if key in record and not _valid_timestamp(record[key])
        ]
        errors.extend(stamp_errors)
        new_errors = (
            _new_finding_errors(label, number, record, overlay)
            if overlay is not None and number > cutover.lines else []
        )
        errors.extend(new_errors)
        if schema_errors or stamp_errors or new_errors:
            continue
        if record["record_type"] == "decision":
            if record["finding_ref"] not in seen_refs:
                errors.append(f"{label}:{number}: decision finding_ref {record['finding_ref']!r} does not match a finding on an earlier line")
                continue
            target = record.get("duplicate_of")
            if target is not None and target == record["finding_ref"]:
                errors.append(f"{label}:{number}: duplicate_of {target!r} references the finding itself")
                continue
            if target is not None and target not in seen_refs:
                errors.append(f"{label}:{number}: duplicate_of {target!r} does not match an earlier finding_ref")
                continue
        if record["record_type"] == "finding":
            ref = record["finding_ref"]
            if ref in seen_refs:
                errors.append(f"{label}:{number}: duplicate finding_ref {ref!r} (first seen on line {seen_refs[ref]})")
                continue
            target = record.get("duplicate_of")
            if target is not None and target == ref:
                errors.append(f"{label}:{number}: duplicate_of {target!r} references the finding itself")
                continue
            if target is not None and target not in seen_refs:
                errors.append(f"{label}:{number}: duplicate_of {target!r} does not match an earlier finding_ref")
                continue
            seen_refs[ref] = number
        records.append((number, record))
    with_lines = [dict(record, _line=number) for number, record in records]
    for closing, cycle_lines in _duplicate_cycles(with_lines, seen_refs):
        shown = ", ".join(f"line {n}" for n in cycle_lines[:MAX_CYCLE_LINES_LISTED])
        total = f" ({len(cycle_lines)} in total)" if len(cycle_lines) > MAX_CYCLE_LINES_LISTED else ""
        errors.append(f"{label}:{closing}: duplicate_of cycle among findings on {shown}{total}")
    return records, errors


def validate_ledger(
    path: Path,
    schema: dict[str, Any] | None = None,
    *,
    cutover: Cutover | None = None,
    overlay_schema: dict[str, Any] | None = None,
) -> list[str]:
    return read_ledger(path, schema, cutover=cutover, overlay_schema=overlay_schema)[1]
