#!/usr/bin/env python3
"""Report review-finding quality per reviewer from the append-only ledger.

Offline; reads docs/metrics/review-findings.v1.jsonl by default.

Metric definitions
- Only outcome_status=CONFIRMED findings count toward metrics. PROPOSED
  findings (agent-proposed, not human-confirmed) are listed separately as
  "unconfirmed" and never enter any count, share or precision.
- precision = (VALID_FIXED + VALID_DEFERRED) / (VALID_FIXED + VALID_DEFERRED + INVALID).
  UNKNOWN and DUPLICATE are excluded from the denominator and reported
  separately; UNKNOWN is never counted as valid or invalid.
- duplicate share = DUPLICATE / confirmed findings; unknown share =
  UNKNOWN / confirmed findings.
- Every percentage is printed with numerator/denominator. A zero denominator
  prints "no data", never 0% or 100%.
- findings per review_round counts confirmed findings by round.
- Outcome and status are the EFFECTIVE ones (see review_ledger.effective_findings):
  the latest CONFIRMED decision, else the latest decision, else the finding's own;
  "latest" is line order. A PROPOSED decision after a confirmed outcome never changes
  the metrics; it is counted as a pending proposal until a later CONFIRMED decision
  settles it. Decisions never edit earlier lines.
- escaped defects are counted from escaped_defect records (not per reviewer).
- Per model (issue #75): each reviewer also gets a `by_model` table with the same numbers per
  recorded model. A missing or null model is labelled "(not recorded)" (legacy, never
  confirmed as anything); the literal "unknown" means "not knowable". Reviewer `other` stays
  one pooled row; only its by-model rows and warnings are grouped by (reviewer_detail, model).
  Warnings never change the exit code: WARNING [mixed_model] (two or more versioned models in
  one series, the real-change alarm), WARNING [mixed_effort] (two or more recorded efforts
  within one model), NOTE [legacy_vs_new] (unrecorded or unknown mixed with other labels:
  cannot be shown to be the same model), NOTE [unknown_model] (a series containing "unknown"
  cannot reveal model changes inside it). A series' labels count every finding, confirmed or not.

Exit codes: 0 report produced (including empty ledger), 1 ledger invalid.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools.review_ledger import (  # noqa: E402
    DEFAULT_LEDGER, UNKNOWN, Cutover, effective_findings, read_ledger, token_problem,
)

OUTCOMES = ["VALID_FIXED", "VALID_DEFERRED", "INVALID", "DUPLICATE", "UNKNOWN"]
NOT_RECORDED = "(not recorded)"


def ratio(numerator: int, denominator: int) -> dict[str, Any]:
    pct = round(100.0 * numerator / denominator, 1) if denominator else None
    return {"numerator": numerator, "denominator": denominator, "percent": pct}


def format_ratio(value: dict[str, Any]) -> str:
    if not value["denominator"]:
        return "no data"
    return f"{value['numerator']}/{value['denominator']} ({value['percent']:.1f}%)"


def _summary(mine: list[dict[str, Any]]) -> dict[str, Any]:
    confirmed = [r for r in mine if r["outcome_status"] == "CONFIRMED"]
    by_outcome = Counter(r["outcome"] for r in confirmed)
    valid = by_outcome["VALID_FIXED"] + by_outcome["VALID_DEFERRED"]
    total = len(confirmed)
    return {
        "total_findings": len(mine),
        "confirmed": total,
        "unconfirmed_proposed": len(mine) - total,
        "pending_proposals_on_confirmed": sum(len(r["pending_proposals"]) for r in confirmed),
        "outcomes": {o: by_outcome[o] for o in OUTCOMES},
        "precision": ratio(valid, valid + by_outcome["INVALID"]),
        "duplicate_share": ratio(by_outcome["DUPLICATE"], total),
        "unknown_share": ratio(by_outcome["UNKNOWN"], total),
        "unknown_count": by_outcome["UNKNOWN"],
        "findings_per_round": {str(k): v for k, v in sorted(Counter(r["review_round"] for r in confirmed).items())},
    }


def _model_label(finding: dict[str, Any]) -> str:
    return finding.get("model") or NOT_RECORDED


def _detail_label(finding: dict[str, Any]) -> str:
    return finding.get("reviewer_detail") or NOT_RECORDED


def _is_versioned(label: str) -> bool:
    """A real versioned id: the same token rule new findings must pass (no placeholder words)."""
    return token_problem(label, need_digit=True, allow_unknown=False) is None


def _series_warnings(reviewer: str, detail: str | None, mine: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Warnings for one reviewer series (for `other`: one reviewer_detail)."""
    who = f"reviewer '{reviewer}'" + (f" ({detail})" if detail is not None else "")
    base = {"reviewer": reviewer, **({"reviewer_detail": detail} if detail is not None else {})}
    labels = sorted({_model_label(r) for r in mine})
    versioned = [label for label in labels if _is_versioned(label)]
    out: list[dict[str, Any]] = []
    if len(versioned) >= 2:
        out.append({**base, "kind": "mixed_model", "severity": "WARNING", "models": versioned, "message":
            f"{who} spans {len(versioned)} distinct versioned models: {', '.join(versioned)}. "
            "Pooled precision is not comparable; use the per-model rows."})
    loose = [label for label in labels if not _is_versioned(label)]
    if loose and len(labels) >= 2:
        counts = Counter(_model_label(r) for r in mine)
        shown = ", ".join(f"{label} ({counts[label]})" for label in labels)
        out.append({**base, "kind": "legacy_vs_new", "severity": "NOTE", "models": labels, "message":
            f"{who} has findings recorded as {shown}; these cannot be shown to be the same model; "
            "pooled precision may mix models."})
    if UNKNOWN in labels:
        out.append({**base, "kind": "unknown_model", "severity": "NOTE", "models": [UNKNOWN], "message":
            f"{who} has findings with model 'unknown': a model change inside 'unknown' cannot be detected."})
    for label in labels:
        efforts = sorted({r["effort"] for r in mine if _model_label(r) == label and r.get("effort") not in (None, UNKNOWN)})
        if len(efforts) >= 2:
            out.append({**base, "kind": "mixed_effort", "severity": "WARNING", "model": label, "efforts": efforts, "message":
                f"{who} model '{label}' spans {len(efforts)} recorded effort levels: {', '.join(efforts)}."})
    return out


def compute_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    findings = effective_findings(records)
    escaped = [r for r in records if r["record_type"] == "escaped_defect"]
    reviewers: dict[str, dict[str, Any]] = {}
    warnings: list[dict[str, Any]] = []
    for name in sorted({r["reviewer"] for r in findings}):
        mine = [r for r in findings if r["reviewer"] == name]
        reviewers[name] = _summary(mine)
        # `other` keeps one pooled row above; its model rows and warnings are per reviewer_detail.
        series = [(None, mine)] if name != "other" else [
            (detail, [r for r in mine if _detail_label(r) == detail]) for detail in sorted({_detail_label(r) for r in mine})
        ]
        rows: list[dict[str, Any]] = []
        for detail, members in series:
            warnings.extend(_series_warnings(name, detail, members))
            for label in sorted({_model_label(r) for r in members}, key=lambda value: (value != NOT_RECORDED, value)):
                row = {"model": label, **_summary([r for r in members if _model_label(r) == label])}
                if detail is not None:
                    row = {"reviewer_detail": detail, **row}
                rows.append(row)
        reviewers[name]["by_model"] = rows
    return {
        "no_data": not any(m["confirmed"] for m in reviewers.values()),
        "reviewers": reviewers,
        "warnings": warnings,
        "escaped_defects": {
            "count": len(escaped),
            "without_known_introducing_pr": sum(1 for r in escaped if r["introduced_by_pr"] is None),
        },
    }


def render_text(metrics: dict[str, Any]) -> str:
    lines: list[str] = []
    if not metrics["reviewers"]:
        lines.append("No review-finding data: the ledger has no finding records.")
    elif metrics["no_data"]:
        lines.append("No confirmed review-finding data: every finding is still unconfirmed (PROPOSED).")
    for name, m in metrics["reviewers"].items():
        lines.append(f"Reviewer: {name}")
        lines.append(f"  total findings recorded: {m['total_findings']} (confirmed {m['confirmed']}, unconfirmed/PROPOSED {m['unconfirmed_proposed']})")
        if m["pending_proposals_on_confirmed"]:
            lines.append(f"  pending proposals on already-confirmed findings (not counted): {m['pending_proposals_on_confirmed']}")
        lines.append("  confirmed by outcome: " + ", ".join(f"{o}={m['outcomes'][o]}" for o in OUTCOMES))
        lines.append(f"  precision {format_ratio(m['precision'])}  [excludes UNKNOWN and DUPLICATE]")
        lines.append(f"  duplicate share {format_ratio(m['duplicate_share'])}")
        lines.append(f"  unknown share {format_ratio(m['unknown_share'])}")
        rounds = ", ".join(f"round {k}: {v}" for k, v in m["findings_per_round"].items()) or "no data"
        lines.append(f"  confirmed findings per review round: {rounds}")
        lines.append("  by model:")
        for row in m["by_model"]:
            name_col = row["model"] if "reviewer_detail" not in row else f"{row['reviewer_detail']} / {row['model']}"
            lines.append(
                f"    {name_col}: findings {row['total_findings']}, confirmed {row['confirmed']}, "
                f"precision {format_ratio(row['precision'])}"
            )
        for warning in (w for w in metrics["warnings"] if w["reviewer"] == name):
            lines.append(f"  {warning['severity']} [{warning['kind']}]: {warning['message']}")
    esc = metrics["escaped_defects"]
    lines.append(f"Escaped defects: {esc['count']} (introducing PR not shown: {esc['without_known_introducing_pr']})")
    return "\n".join(lines)


def main(argv: list[str] | None = None, *, cutover: Cutover | None = None) -> int:
    """`cutover` is a test seam (no CLI flag, so an operator cannot weaken the rule)."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)
    records, errors = read_ledger(args.ledger, cutover=cutover)
    if errors:
        print("Ledger invalid; refusing to report:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    metrics = compute_metrics([record for _, record in records])
    print(json.dumps(metrics, indent=2) if args.json else render_text(metrics))
    return 0


if __name__ == "__main__":
    sys.exit(main())
