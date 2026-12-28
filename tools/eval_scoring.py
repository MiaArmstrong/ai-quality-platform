#!/usr/bin/env python3
"""Shared offline scorer for tool-vs-corpus comparisons (issue #68, design section 5-8).

Scores recorded adapter verdicts against a frozen answer key and a frozen
applicability matrix. Offline, stdlib only. It never runs a tool; it only reads
verdicts that an adapter's pure `parse_raw` produced from recorded output.

Rules (fail closed; every one has a guard test):
- Applicability comes from the frozen MATRIX, never from the adapter. An adapter
  "not_applicable" where the matrix says the case is scored is a tool_error.
- "Flagged" is decided by the per-tool flag list (a) for every case, controls
  included. The scorer re-derives it from the signals; a verdict whose self-declared status
  disagrees is counted and the derived status is used. Attribution (list (b), per
  category, or locator overlap with the key's claim span / line range) decides
  only whether a flag on a seeded case counts toward recall. A locator is a
  claim span or a line range, never a whole file.
- Recall = attributed catches / applicable seeded cases. N/A, not-extractable
  and tool_error are never a catch or a miss; each count is shown.
- FP rate = flagged controls / controls whose input form exists, pooled over
  all categories. Scope-N/A and "not extractable" never remove a control.
- Every rate carries its denominator and a 95% Wilson interval. n < 10 is
  "underpowered". No rate is printed for an empty denominator, and no headline
  for a cell with 0 applicable controls.
- The adapter's self-declared status is never trusted: it is derived from the signals and list (a);
  disagreements are counted and shown. Locators are bounded (MAX_LOCATOR_*), so no whole file attributes.
- Scoring refuses a run whose manifest does not match the hashes of what is
  being scored, or that lacks the owner-review record.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field
from datetime import date as _date
from typing import Any, Mapping

Z = 1.96
UNDERPOWERED_BELOW = 10
UNRELIABLE_ERROR_SHARE = 0.10  # strictly more than this share of errors => unreliable

STATUSES = ("flagged", "not_flagged", "tool_error", "not_applicable")
APPLICABILITY = ("applicable", "scope_na", "input_na", "not_extractable")
MAX_LOCATOR_SPAN = 2000  # characters; a wider "span" is a whole-file claim, not a claim span (PR 2 may tighten)
MAX_LOCATOR_LINES = 200  # lines; same for a line range
THRESHOLDS = {
    "underpowered_below": UNDERPOWERED_BELOW, "unreliable_error_share": UNRELIABLE_ERROR_SHARE,
    "max_locator_span": MAX_LOCATOR_SPAN, "max_locator_lines": MAX_LOCATOR_LINES,
}
_HASH_RE = re.compile(r"[0-9a-f]{64}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


class ScoringError(ValueError):
    """Bad scoring input, or a refusal (manifest mismatch, missing owner review)."""


# --- Verdict model and adapter interface -------------------------------------------------

@dataclass(frozen=True)
class Signal:
    rule: str
    kind: str = ""
    locator: Mapping[str, Any] | None = None
    excerpt: str = ""


@dataclass(frozen=True)
class Verdict:
    status: str
    signals: tuple[Signal, ...] = ()
    gate_result: str | None = None  # the tool's own overall result; recorded, never scored
    parse_check: Mapping[str, Any] | None = None  # {expected, observed, ok}


class Adapter:
    """Pure, offline adapter interface. The scorer never calls `applicable`; see collect_verdicts."""

    name = ""
    version_pin = ""
    license = ""
    input_kind = ""

    def applicable(self, case: "Case") -> tuple[bool, str]:
        raise NotImplementedError

    def build_input(self, case_dir: Any, workdir: Any) -> Any:
        raise NotImplementedError

    def parse_raw(self, raw_output: Any) -> Verdict:
        raise NotImplementedError


def collect_verdicts(adapter: Adapter, cases: list["Case"], raw_outputs: Mapping[str, Any]) -> dict[str, Verdict]:
    """Run adapter.applicable/parse_raw over recorded outputs. A missing raw output yields no verdict
    (the scorer turns that into tool_error); a parse_raw exception yields a tool_error verdict."""
    verdicts: dict[str, Verdict] = {}
    for case in cases:
        ok, _reason = adapter.applicable(case)
        if not ok:
            verdicts[case.case_id] = Verdict("not_applicable")
        elif case.case_id in raw_outputs:
            try:
                verdicts[case.case_id] = adapter.parse_raw(raw_outputs[case.case_id])
            except Exception:  # noqa: BLE001 - fail closed on any adapter parse failure
                verdicts[case.case_id] = Verdict("tool_error")
    return verdicts


# --- Frozen inputs -----------------------------------------------------------------------

@dataclass(frozen=True)
class Case:
    case_id: str
    seeded: bool
    category: str = ""  # e.g. "C1"; seeded only
    sub_variant: str = ""  # e.g. "a"; seeded only
    locator: Mapping[str, Any] | None = None  # seeded: key claim span or line range
    control_type: str = ""  # controls only, e.g. "honest_defective"


@dataclass(frozen=True)
class ToolConfig:
    name: str
    flag_rules: frozenset[str]  # list (a): decides "flagged" for every case
    attribution_rules: Mapping[str, frozenset[str]]  # list (b): category -> rules; attribution only


@dataclass
class Rate:
    k: int
    n: int
    lo: float | None
    hi: float | None
    underpowered: bool

    def text(self) -> str:
        if self.n == 0:
            return "no applicable cases"
        pct = 100.0 * self.k / self.n
        mark = " UNDERPOWERED" if self.underpowered else ""
        return f"{self.k}/{self.n} ({pct:.1f}%) CI95 [{self.lo:.2f}, {self.hi:.2f}]{mark}"


def wilson(k: int, n: int) -> tuple[float, float] | None:
    if n <= 0:
        return None
    if not 0 <= k <= n:
        raise ScoringError(f"invalid k/n {k}/{n}")
    p = k / n
    z2 = Z * Z
    centre = p + z2 / (2 * n)
    spread = Z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))
    denom = 1 + z2 / n
    return max(0.0, (centre - spread) / denom), min(1.0, (centre + spread) / denom)


def make_rate(k: int, n: int) -> Rate:
    interval = wilson(k, n)
    lo, hi = interval if interval else (None, None)
    return Rate(k, n, lo, hi, n < UNDERPOWERED_BELOW)


# --- Locators ----------------------------------------------------------------------------

def _interval(locator: Any) -> tuple[str, str, int, int] | None:
    """(form, kind, start, end) or None. Whole-file or malformed locators have no interval."""
    if not isinstance(locator, Mapping) or not isinstance(locator.get("form"), str) or not locator["form"]:
        return None
    for kind in ("span", "lines"):
        value = locator.get(kind)
        if value is None:
            continue
        if (isinstance(value, (list, tuple)) and len(value) == 2
                and all(isinstance(v, int) and not isinstance(v, bool) for v in value)):
            lo, hi = value
            ok = (0 <= lo < hi and hi - lo <= MAX_LOCATOR_SPAN) if kind == "span" else (
                1 <= lo <= hi and hi - lo + 1 <= MAX_LOCATOR_LINES)
            if ok:
                return locator["form"], kind, lo, hi
        return None
    return None


def locators_overlap(a: Any, b: Any) -> bool:
    ia, ib = _interval(a), _interval(b)
    if ia is None or ib is None or ia[:2] != ib[:2]:
        return False
    if ia[1] == "span":  # half-open character offsets
        return ia[2] < ib[3] and ib[2] < ia[3]
    return ia[2] <= ib[3] and ib[2] <= ia[3]  # inclusive line numbers


# --- Hashing and manifest ----------------------------------------------------------------

def hash_object(obj: Any) -> str:
    data = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _derived_hashes(cases, matrix, tools) -> dict[str, str]:
    return {
        "answer_key": hash_object([asdict(c) for c in sorted(cases, key=lambda c: c.case_id)]),
        "applicability_matrix": hash_object(matrix),
        "flag_lists": hash_object({t.name: sorted(t.flag_rules) for t in tools}),
        "attribution_lists": hash_object(
            {t.name: {c: sorted(r) for c, r in t.attribution_rules.items()} for t in tools}
        ),
    }


def verify_manifest(manifest: Mapping[str, Any], actual_hashes: Mapping[str, str]) -> None:
    """Refuse (ScoringError) unless the manifest matches `actual_hashes` exactly, records the scorer
    thresholds, and carries a valid owner-review record bound to the corpus hash."""
    if not isinstance(manifest, Mapping) or not isinstance(manifest.get("hashes"), Mapping):
        raise ScoringError("manifest missing or has no hashes")
    declared = manifest["hashes"]
    if set(declared) != set(actual_hashes):
        raise ScoringError(f"manifest hash keys differ: {sorted(set(declared) ^ set(actual_hashes))}")
    for key, value in actual_hashes.items():
        if not _is_hash(declared[key]) or not _is_hash(value):
            raise ScoringError(f"manifest hash for {key} is not a 64-char lowercase hex digest")
        if declared[key] != value:
            raise ScoringError(f"manifest hash mismatch for {key}")
    thresholds = manifest.get("thresholds")
    if (not isinstance(thresholds, Mapping) or set(thresholds) != set(THRESHOLDS)
            or any(type(thresholds[k]) is not type(v) or thresholds[k] != v for k, v in THRESHOLDS.items())):
        raise ScoringError("manifest thresholds do not match the scorer")
    review = manifest.get("owner_review")
    if (not isinstance(review, Mapping) or review.get("reviewer") != "owner" or not _is_date(review.get("date"))
            or "corpus" not in declared or review.get("corpus_hash") != declared["corpus"]):
        raise ScoringError("freeze refused: owner-review record missing or not bound to the corpus hash")


def _is_hash(value: Any) -> bool:
    return isinstance(value, str) and _HASH_RE.fullmatch(value) is not None


def _is_date(value: Any) -> bool:
    if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
        return False
    try:
        _date.fromisoformat(value)
    except ValueError:
        return False
    return True


# --- Scoring -----------------------------------------------------------------------------

def _validate(cases: list[Case], matrix: Mapping[str, Mapping[str, str]], tools: list[ToolConfig]) -> None:
    ids = [c.case_id for c in cases]
    if len(set(ids)) != len(ids):
        raise ScoringError("duplicate case_id")
    for c in cases:
        if c.seeded and (not c.category or _interval(c.locator) is None):
            raise ScoringError(f"seeded case {c.case_id} needs a category and a span/line-range locator")
    names = [t.name for t in tools]
    if len(set(names)) != len(names) or set(matrix) != set(names):
        raise ScoringError("matrix tools must equal the configured tools, without duplicates")
    for t in tools:
        if set(matrix[t.name]) != set(ids):
            raise ScoringError(f"matrix for {t.name} must cover exactly the cases")
        if any(v not in APPLICABILITY for v in matrix[t.name].values()):
            raise ScoringError(f"matrix for {t.name} has an unknown applicability value")
        for cat, rules in t.attribution_rules.items():
            if not rules <= t.flag_rules:
                raise ScoringError(f"attribution list (b) for {t.name}/{cat} is not a subset of flag list (a)")


def classify(verdict: Verdict | None, cfg: ToolConfig) -> str:
    """flagged | not_flagged | tool_error | not_applicable, re-derived from the signals."""
    if verdict is None or not isinstance(verdict, Verdict) or verdict.status not in STATUSES:
        return "tool_error"
    if verdict.status == "not_applicable":
        return verdict.status
    # A self-declared tool_error is not trusted either: only a failed/missing parse_check, a bad
    # signal or a missing recorded output is a genuine tool error.
    pc = verdict.parse_check
    if not isinstance(pc, Mapping) or pc.get("ok") is not True:
        return "tool_error"
    if not all(isinstance(s, Signal) and isinstance(s.rule, str) for s in verdict.signals):
        return "tool_error"
    # The status is derived from the signals and list (a); the adapter's own status is never trusted.
    return "flagged" if any(s.rule in cfg.flag_rules for s in verdict.signals) else "not_flagged"


def disagrees(verdict: Verdict | None, outcome: str) -> bool:
    """True when a scored verdict's self-declared status differs from the derived one (shown, not hidden)."""
    return outcome in ("flagged", "not_flagged") and verdict is not None and verdict.status != outcome


def _attributed(case: Case, verdict: Verdict, cfg: ToolConfig) -> bool:
    cat_rules = cfg.attribution_rules.get(case.category, frozenset())
    return any(s.rule in cat_rules or locators_overlap(s.locator, case.locator)
               for s in verdict.signals if s.rule in cfg.flag_rules)


@dataclass
class Counts:
    k: int = 0
    n: int = 0
    errors: int = 0
    na_input: int = 0
    na_scope: int = 0
    not_extractable: int = 0
    unattributed: list[str] = field(default_factory=list)
    scope_na_raw_flags: int = 0
    status_disagreement: int = 0

    def unreliable(self) -> bool:
        total = self.n + self.errors
        return total > 0 and self.errors / total > UNRELIABLE_ERROR_SHARE


def _count_seeded(cases, matrix_row, verdicts, cfg) -> Counts:
    c = Counts()
    for case in cases:
        state = matrix_row[case.case_id]
        verdict = verdicts.get(case.case_id)
        if state == "input_na":
            c.na_input += 1
        elif state == "scope_na":
            c.na_scope += 1
            c.scope_na_raw_flags += classify(verdict, cfg) == "flagged"
        elif state == "not_extractable":
            c.not_extractable += 1
        else:
            outcome = classify(verdict, cfg)
            if outcome in ("tool_error", "not_applicable"):  # adapter N/A where scored => error
                c.errors += 1
                continue
            c.n += 1
            c.status_disagreement += disagrees(verdict, outcome)
            if outcome == "flagged":
                if _attributed(case, verdict, cfg):
                    c.k += 1
                else:
                    c.unattributed.append(case.case_id)
    return c


def _count_controls(cases, matrix_row, verdicts, cfg) -> Counts:
    c = Counts()
    for case in cases:
        if matrix_row[case.case_id] == "input_na":  # only a missing input form removes a control
            c.na_input += 1
            continue
        outcome = classify(verdicts.get(case.case_id), cfg)
        if outcome in ("tool_error", "not_applicable"):  # input exists, so N/A cannot hide a control
            c.errors += 1
            continue
        c.n += 1
        c.status_disagreement += disagrees(verdicts.get(case.case_id), outcome)
        c.k += outcome == "flagged"
    return c


def _cell_keys(case: Case) -> list[str]:
    return [f"{case.category}.{case.sub_variant}" if case.sub_variant else case.category, case.category, "ALL"]


def score_tool(cases: list[Case], matrix_row: Mapping[str, str], verdicts: Mapping[str, Verdict],
               cfg: ToolConfig) -> dict[str, Any]:
    seeded = [c for c in cases if c.seeded]
    controls = [c for c in cases if not c.seeded]
    fp = _count_controls(controls, matrix_row, verdicts, cfg)
    fp_rate = make_rate(fp.k, fp.n)
    cell_names = sorted({k for c in seeded for k in _cell_keys(c)})
    cells = {}
    for name in cell_names:
        members = [c for c in seeded if name in _cell_keys(c)]
        counts = _count_seeded(members, matrix_row, verdicts, cfg)
        recall = make_rate(counts.k, counts.n)
        if recall.n == 0:
            headline = None
            reason = "no applicable cases"
        elif fp_rate.n == 0:
            headline = None
            reason = "no headline: 0 applicable controls"
        else:
            headline = f"recall {recall.text()}; FP {fp_rate.text()}"
            reason = None
        cells[name] = {
            "recall": recall,
            # extra row: not-extractable cases counted as misses (design section 7)
            "recall_not_extractable_as_miss": make_rate(counts.k, counts.n + counts.not_extractable),
            "counts": counts, "headline": headline, "headline_refused": reason,
            "unreliable": counts.unreliable() or fp.unreliable(),
        }
    typed = {}
    for ctype in sorted({c.control_type for c in controls if c.control_type}):
        sub = _count_controls([c for c in controls if c.control_type == ctype], matrix_row, verdicts, cfg)
        typed[ctype] = {"fp": make_rate(sub.k, sub.n), "counts": sub}
    all_cell = cells.get("ALL")
    no_rates = fp.n == 0 and (all_cell is None or all_cell["recall"].n == 0)
    all_error = no_rates and (fp.errors + (all_cell["counts"].errors if all_cell else 0)) > 0
    return {"tool": cfg.name, "cells": cells, "fp": fp_rate, "fp_counts": fp, "fp_by_control_type": typed,
            "no_rates": no_rates, "all_error": all_error}


def score_run(cases: list[Case], matrix: Mapping[str, Mapping[str, str]], tools: list[ToolConfig],
              records: Mapping[str, Mapping[str, Verdict]], manifest: Mapping[str, Any],
              external_hashes: Mapping[str, str]) -> list[dict[str, Any]]:
    """Score every tool. Refuses unless `manifest` matches the scored inputs (hashes derived here for
    the key, matrix and lists, plus `external_hashes` for corpus-level files) and has an owner review."""
    if not tools or not any(c.seeded for c in cases) or all(c.seeded for c in cases):
        raise ScoringError("refusing to score: need at least one tool, one seeded case and one control")
    _validate(cases, matrix, tools)
    derived = _derived_hashes(cases, matrix, tools)
    overlap = set(derived) & set(external_hashes)
    if overlap:
        raise ScoringError(f"external hashes may not override derived ones: {sorted(overlap)}")
    verify_manifest(manifest, {**derived, **external_hashes})
    return [score_tool(cases, matrix[t.name], records.get(t.name, {}), t) for t in tools]


# --- Report ------------------------------------------------------------------------------

def render_report(results: list[dict[str, Any]]) -> str:
    out: list[str] = []
    for r in results:
        out.append(f"== {r['tool']} ==")
        fp, fc = r["fp"], r["fp_counts"]
        if r["no_rates"]:
            note = " UNRELIABLE (all applicable cases are tool errors)" if r["all_error"] else ""
            out.append(f"no rates: no applicable cases{note}")
        out.append(f"FP (pooled controls): {fp.text()}; N/A input {fc.na_input}; tool errors {fc.errors}; "
                   f"status disagreements {fc.status_disagreement}")
        for ctype, row in r["fp_by_control_type"].items():
            out.append(f"  FP control type {ctype}: {row['fp'].text()}")
        for name, cell in r["cells"].items():
            c = cell["counts"]
            out.append(
                f"[{name}] recall {cell['recall'].text()}; with not-extractable as misses "
                f"{cell['recall_not_extractable_as_miss'].text()}; N/A input {c.na_input}, scope {c.na_scope} "
                f"(raw flags {c.scope_na_raw_flags}); not extractable {c.not_extractable}; tool errors {c.errors}; "
                f"unattributed flags {len(c.unattributed)}; status disagreements {c.status_disagreement}" + (" UNRELIABLE" if cell["unreliable"] else "")
            )
            out.append("  headline: " + (cell["headline"] or f"none ({cell['headline_refused']})"))
    return "\n".join(out) + "\n"
