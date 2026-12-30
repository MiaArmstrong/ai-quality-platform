from __future__ import annotations

import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path

from tools import review_metrics
from tools.review_ledger import DEFAULT_LEDGER, effective_findings, read_ledger, validate_ledger
from tools.validate_contracts import validate_repository

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/review_findings_synthetic.v1.jsonl"

BASE_FINDING = {
    "record_type": "finding", "pr_number": 9100, "pr_head_sha": "abc1234", "reviewer": "codex", "model": None,
    "review_round": 1, "finding_ref": "https://example.com/pr/9100#c1", "reviewer_severity": "P1",
    "outcome": "VALID_FIXED", "outcome_status": "CONFIRMED", "decided_by": "synthetic-human",
    "decided_at": "2026-01-01T00:00:00Z",
}
BASE_ESCAPED = {
    "record_type": "escaped_defect", "defect_ref": "https://example.com/issues/9200", "introduced_by_pr": None,
    "evidence": "Synthetic evidence.", "recorded_by": "synthetic-human", "recorded_at": "2026-01-02T00:00:00Z",
}


def finding(**overrides):
    record = copy.deepcopy(BASE_FINDING)
    record.update(overrides)
    for key in [k for k, v in overrides.items() if v is ...]:
        del record[key]
    return record


class LedgerFile:
    """Write lines to a temp ledger and return its path."""

    def __init__(self, test: unittest.TestCase, lines: list[object]):
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "ledger.jsonl"
        self.path.write_text(
            "".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines), encoding="utf-8"
        )


def metrics_for(path: Path) -> dict:
    records, errors = read_ledger(path)
    assert not errors, errors
    return review_metrics.compute_metrics([record for _, record in records])


class MetricsTests(unittest.TestCase):
    def test_precision_matches_hand_computed_values_for_two_reviewers(self):
        # Hand-computed from the fixture: codex confirmed VALID 3 (2 fixed + 1 deferred), INVALID 1 -> 3/4.
        # adversarial_verifier confirmed VALID 2, INVALID 3 -> 2/5.
        reviewers = metrics_for(FIXTURE)["reviewers"]
        self.assertGreaterEqual(len(reviewers), 2)
        self.assertEqual(reviewers["codex"]["precision"], {"numerator": 3, "denominator": 4, "percent": 75.0})
        self.assertEqual(
            reviewers["adversarial_verifier"]["precision"], {"numerator": 2, "denominator": 5, "percent": 40.0}
        )

    def test_unknown_and_duplicate_excluded_from_precision_and_reported_separately(self):
        codex = metrics_for(FIXTURE)["reviewers"]["codex"]
        self.assertEqual(codex["outcomes"]["UNKNOWN"], 1)
        self.assertEqual(codex["unknown_count"], 1)
        self.assertEqual(codex["unknown_share"], {"numerator": 1, "denominator": 6, "percent": 16.7})
        self.assertEqual(codex["duplicate_share"], {"numerator": 1, "denominator": 6, "percent": 16.7})
        # Denominator is valid+invalid only (4), not confirmed total (6).
        self.assertEqual(codex["precision"]["denominator"], 4)

    def test_unknown_only_reviewer_has_no_precision(self):
        path = LedgerFile(self, [finding(outcome="UNKNOWN"), finding(outcome="UNKNOWN", finding_ref="https://example.com/pr/9100#c2")]).path
        m = metrics_for(path)["reviewers"]["codex"]
        self.assertEqual(m["unknown_count"], 2)
        self.assertEqual(m["precision"]["percent"], None)
        self.assertEqual(review_metrics.format_ratio(m["precision"]), "no data")

    def test_proposed_findings_excluded_from_metrics_and_listed_separately(self):
        reviewers = metrics_for(FIXTURE)["reviewers"]
        # codex has 7 records, 1 PROPOSED INVALID; if it counted, precision would be 3/5.
        self.assertEqual(reviewers["codex"]["total_findings"], 7)
        self.assertEqual(reviewers["codex"]["confirmed"], 6)
        self.assertEqual(reviewers["codex"]["unconfirmed_proposed"], 1)
        self.assertEqual(reviewers["codex"]["outcomes"]["INVALID"], 1)
        self.assertEqual(reviewers["adversarial_verifier"]["unconfirmed_proposed"], 1)
        self.assertEqual(reviewers["adversarial_verifier"]["outcomes"]["VALID_FIXED"], 2)

    def test_reviewer_with_only_proposed_findings_reports_no_data(self):
        other = metrics_for(FIXTURE)["reviewers"]["other"]
        self.assertEqual((other["confirmed"], other["unconfirmed_proposed"]), (0, 1))
        for key in ("precision", "duplicate_share", "unknown_share"):
            self.assertEqual(review_metrics.format_ratio(other[key]), "no data")
            self.assertIsNone(other[key]["percent"])
        self.assertEqual(other["findings_per_round"], {})

    def test_zero_denominator_never_prints_zero_or_hundred_percent(self):
        self.assertEqual(review_metrics.format_ratio(review_metrics.ratio(0, 0)), "no data")
        text = review_metrics.render_text(metrics_for(FIXTURE))
        self.assertIn("precision no data", text)
        self.assertNotIn("(100.0%)", text.split("Reviewer: other")[1])

    def test_every_percentage_is_printed_with_numerator_and_denominator(self):
        text = review_metrics.render_text(metrics_for(FIXTURE))
        self.assertIn("precision 3/4 (75.0%)", text)
        self.assertIn("precision 2/5 (40.0%)", text)
        self.assertIn("duplicate share 1/6 (16.7%)", text)
        lines_with_percent = [line for line in text.splitlines() if "%" in line]
        self.assertGreaterEqual(len(lines_with_percent), 6)
        for line in lines_with_percent:
            self.assertRegex(line, r"\d+/\d+ \(\d+\.\d%\)")

    def test_findings_per_round_counts_confirmed_only(self):
        reviewers = metrics_for(FIXTURE)["reviewers"]
        self.assertEqual(reviewers["codex"]["findings_per_round"], {"1": 3, "2": 3})
        self.assertEqual(reviewers["adversarial_verifier"]["findings_per_round"], {"1": 3, "2": 2})

    def test_escaped_defects_counted(self):
        self.assertEqual(
            metrics_for(FIXTURE)["escaped_defects"], {"count": 2, "without_known_introducing_pr": 1}
        )

    def test_empty_ledger_reports_no_data_and_exit_zero(self):
        path = LedgerFile(self, []).path
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = review_metrics.main(["--ledger", str(path)])
        self.assertEqual(code, 0)
        self.assertIn("No review-finding data", out.getvalue())
        self.assertNotIn("0.0%", out.getvalue())
        self.assertNotIn("100.0%", out.getvalue())

    def test_json_output(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = review_metrics.main(["--ledger", str(FIXTURE), "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["reviewers"]["codex"]["precision"]["numerator"], 3)
        self.assertEqual(data["escaped_defects"]["count"], 2)

    def test_invalid_ledger_exits_nonzero_without_report(self):
        path = LedgerFile(self, [finding(outcome="MAYBE")]).path
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = review_metrics.main(["--ledger", str(path)])
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("ledger.jsonl:1", err.getvalue())


def decision(**overrides):
    record = {
        "record_type": "decision", "finding_ref": BASE_FINDING["finding_ref"], "outcome": "VALID_FIXED",
        "outcome_status": "CONFIRMED", "decided_by": "synthetic-human", "decided_at": "2026-01-05T00:00:00Z",
    }
    record.update(overrides)
    return record


def ref(n):
    return f"https://example.com/pr/9100#c{n}"


class DecisionTests(unittest.TestCase):
    def precision(self, lines):
        path = LedgerFile(self, lines).path
        self.assertEqual(validate_ledger(path), [])
        return metrics_for(path)["reviewers"]["codex"]

    def test_proposed_finding_confirmed_by_decision_counts(self):
        before = self.precision([finding(outcome_status="PROPOSED")])
        self.assertEqual((before["confirmed"], before["unconfirmed_proposed"]), (0, 1))
        after = self.precision([finding(outcome_status="PROPOSED"), decision()])
        self.assertEqual((after["confirmed"], after["unconfirmed_proposed"]), (1, 0))
        self.assertEqual(after["precision"], {"numerator": 1, "denominator": 1, "percent": 100.0})

    def test_latest_decision_wins_including_redecided_confirmed(self):
        lines = [
            finding(outcome_status="PROPOSED"),
            decision(outcome="INVALID"),
            decision(outcome="VALID_FIXED", decided_at="2026-01-06T00:00:00Z"),
        ]
        self.assertEqual(self.precision(lines)["outcomes"]["VALID_FIXED"], 1)
        self.assertEqual(self.precision(lines)["outcomes"]["INVALID"], 0)
        # A later CONFIRMED decision re-decides a CONFIRMED outcome.
        lines.append(decision(outcome="INVALID", decided_at="2026-01-07T00:00:00Z"))
        m = self.precision(lines)
        self.assertEqual((m["outcomes"]["INVALID"], m["outcomes"]["VALID_FIXED"]), (1, 0))

    def test_proposed_decision_after_confirmed_is_ignored_and_listed_pending(self):
        for lines in (
            [finding(), decision(outcome="INVALID", outcome_status="PROPOSED")],  # confirmed on the finding itself
            [finding(outcome_status="PROPOSED"), decision(), decision(outcome="INVALID", outcome_status="PROPOSED")],
        ):
            m = self.precision(lines)
            self.assertEqual((m["confirmed"], m["unconfirmed_proposed"]), (1, 0))
            self.assertEqual((m["outcomes"]["VALID_FIXED"], m["outcomes"]["INVALID"]), (1, 0))
            self.assertEqual(m["precision"], {"numerator": 1, "denominator": 1, "percent": 100.0})
            self.assertEqual(m["pending_proposals_on_confirmed"], 1)
        text = review_metrics.render_text(metrics_for(LedgerFile(self, lines).path))
        self.assertIn("pending proposals on already-confirmed findings (not counted): 1", text)

    def test_later_confirmed_decision_settles_pending_proposals(self):
        proposal = decision(outcome="VALID_DEFERRED", outcome_status="PROPOSED", deferred_issue="#9")
        settled = [finding(), proposal, decision(decided_at="2026-01-08T00:00:00Z")]
        m = self.precision(settled)
        self.assertEqual((m["pending_proposals_on_confirmed"], m["outcomes"]["VALID_FIXED"]), (0, 1))
        self.assertNotIn("pending proposals", review_metrics.render_text(metrics_for(LedgerFile(self, settled).path)))
        # a proposal after the settling confirmation is pending again
        m = self.precision(settled + [decision(outcome="INVALID", outcome_status="PROPOSED")])
        self.assertEqual(m["pending_proposals_on_confirmed"], 1)
        # only a CONFIRMED decision settles proposals; a later proposal does not clear an earlier one
        m = self.precision(settled + [decision(outcome="INVALID", outcome_status="PROPOSED"), decision(outcome="UNKNOWN", outcome_status="PROPOSED")])
        self.assertEqual(m["pending_proposals_on_confirmed"], 2)

    def test_confirmed_after_confirmed_wins(self):
        m = self.precision([finding(), decision(outcome="INVALID")])
        self.assertEqual((m["outcomes"]["INVALID"], m["outcomes"]["VALID_FIXED"]), (1, 0))

    def test_proposed_after_proposed_wins_while_nothing_confirmed(self):
        m = self.precision([finding(outcome_status="PROPOSED"), decision(outcome="INVALID", outcome_status="PROPOSED")])
        self.assertEqual((m["confirmed"], m["unconfirmed_proposed"]), (0, 1))
        records = [r for _, r in read_ledger(LedgerFile(self, [finding(outcome_status="PROPOSED"), decision(outcome="INVALID", outcome_status="PROPOSED")]).path)[0]]
        self.assertEqual(effective_findings(records)[0]["outcome"], "INVALID")

    def test_long_cycle_error_is_capped_and_points_at_closing_line(self):
        n = 13
        findings = [finding(finding_ref=ref(i)) for i in range(1, n + 1)]
        decisions = [decision(finding_ref=ref(i), outcome="DUPLICATE", duplicate_of=ref(i % n + 1)) for i in range(1, n + 1)]
        errors = validate_ledger(LedgerFile(self, findings + decisions).path)
        self.assertEqual(len(errors), 1, errors)
        self.assertTrue(errors[0].startswith(f"ledger.jsonl:{2 * n}:"), errors[0])
        self.assertIn("(13 in total)", errors[0])
        self.assertEqual(errors[0].count("line "), 10)

    def test_line_order_not_decided_at_decides_latest(self):
        m = self.precision([
            finding(outcome_status="PROPOSED"),
            decision(outcome="VALID_FIXED", decided_at="2026-02-01T00:00:00Z"),
            decision(outcome="INVALID", decided_at="2026-01-01T00:00:00Z"),  # later line, earlier timestamp
        ])
        self.assertEqual((m["outcomes"]["INVALID"], m["outcomes"]["VALID_FIXED"]), (1, 0))

    def test_decision_clears_links_of_replaced_outcome_in_effective_output(self):
        lines = [finding(finding_ref=ref(1)),
                 finding(finding_ref=ref(2), outcome="DUPLICATE", duplicate_of=ref(1)),
                 finding(finding_ref=ref(3), outcome="VALID_DEFERRED", deferred_issue="#9101"),
                 decision(finding_ref=ref(2), outcome="INVALID"),
                 decision(finding_ref=ref(3), outcome="VALID_FIXED")]
        records, errors = read_ledger(LedgerFile(self, lines).path)
        self.assertEqual(errors, [])
        by_ref = {f["finding_ref"]: f for f in effective_findings([r for _, r in records])}
        for n in (2, 3):
            self.assertNotIn("duplicate_of", by_ref[ref(n)])
            self.assertNotIn("deferred_issue", by_ref[ref(n)])

    def test_self_duplicate_rejected_for_finding_and_decision(self):
        own = validate_ledger(LedgerFile(self, [finding(outcome="DUPLICATE", duplicate_of=BASE_FINDING["finding_ref"])]).path)
        self.assertEqual(len(own), 1, own)
        self.assertIn("ledger.jsonl:1", own[0])
        self.assertIn("itself", own[0])
        via = validate_ledger(LedgerFile(self, [finding(), decision(outcome="DUPLICATE", duplicate_of=BASE_FINDING["finding_ref"])]).path)
        self.assertEqual(len(via), 1, via)
        self.assertIn("ledger.jsonl:2", via[0])
        self.assertIn("itself", via[0])

    def test_duplicate_cycle_rejected_but_chain_and_broken_cycle_ok(self):
        f1, f2, f3 = (finding(finding_ref=ref(n)) for n in (1, 2, 3))
        d21 = decision(finding_ref=ref(2), outcome="DUPLICATE", duplicate_of=ref(1))
        d12 = decision(finding_ref=ref(1), outcome="DUPLICATE", duplicate_of=ref(2))
        errors = validate_ledger(LedgerFile(self, [f1, f2, d21, d12]).path)
        self.assertEqual(len(errors), 1, errors)
        self.assertTrue(errors[0].startswith("ledger.jsonl:4:"), errors[0])  # line 4 closes the cycle
        self.assertIn("cycle", errors[0])
        self.assertIn("line 1, line 2", errors[0])
        self.assertNotIn("in total", errors[0])
        # A chain (3 -> 2 -> 1) is not a cycle, and a cycle broken by a later decision is not effective.
        d32 = decision(finding_ref=ref(3), outcome="DUPLICATE", duplicate_of=ref(2))
        self.assertEqual(validate_ledger(LedgerFile(self, [f1, f2, f3, d21, d32]).path), [])
        broken = decision(finding_ref=ref(1), outcome="INVALID")
        self.assertEqual(validate_ledger(LedgerFile(self, [f1, f2, d21, d12, broken]).path), [])

    def test_decision_can_change_outcome_and_precision(self):
        base = [
            finding(finding_ref=ref(1), outcome_status="PROPOSED"),  # PROPOSED VALID_FIXED
            finding(finding_ref=ref(2)),  # CONFIRMED VALID_FIXED
        ]
        self.assertEqual(self.precision(base)["precision"], {"numerator": 1, "denominator": 1, "percent": 100.0})
        changed = base + [decision(finding_ref=ref(1), outcome="INVALID")]
        self.assertEqual(self.precision(changed)["precision"], {"numerator": 1, "denominator": 2, "percent": 50.0})

    def test_decision_to_deferred_and_duplicate_use_their_links(self):
        lines = [finding(finding_ref=ref(1)), finding(finding_ref=ref(2), outcome_status="PROPOSED"),
                 decision(finding_ref=ref(2), outcome="DUPLICATE", duplicate_of=ref(1))]
        m = self.precision(lines)
        self.assertEqual(m["outcomes"]["DUPLICATE"], 1)

    def test_decision_for_missing_or_later_finding_rejected_with_line(self):
        missing = validate_ledger(LedgerFile(self, [finding(), decision(finding_ref=ref(99))]).path)
        self.assertEqual(len(missing), 1, missing)
        self.assertIn("ledger.jsonl:2", missing[0])
        later = validate_ledger(LedgerFile(self, [decision(), finding()]).path)
        self.assertEqual(len(later), 1, later)
        self.assertIn("ledger.jsonl:1", later[0])
        self.assertIn("earlier line", later[0])

    def test_decision_conditional_rules_and_repeat_refs(self):
        f = validate_ledger
        self.assertTrue(f(LedgerFile(self, [finding(), decision(outcome="VALID_DEFERRED")]).path))
        self.assertTrue(f(LedgerFile(self, [finding(), decision(outcome="DUPLICATE")]).path))
        self.assertTrue(f(LedgerFile(self, [finding(), decision(outcome="DUPLICATE", duplicate_of=ref(77))]).path))
        self.assertTrue(f(LedgerFile(self, [finding(), decision(extra=1)]).path))
        self.assertEqual(f(LedgerFile(self, [finding(), decision(), decision(outcome="INVALID")]).path), [])


class StrictFieldTests(unittest.TestCase):
    def errors(self, lines):
        return validate_ledger(LedgerFile(self, lines).path)

    def test_timestamps_must_be_datetimes_with_offset(self):
        bad_values = (
            "yesterday", "2026-01-01", "2026-01-01T00:00:00", "2026-13-45T00:00:00Z",
            "20260101T000000Z",  # basic format
            "2026-W01-1T00:00:00Z",  # week date
            "2026-01-01T00Z",  # hour only
            "2026-01-01T00:00Z",  # no seconds
            "2026-01-01t00:00:00Z",  # lowercase t
            "2026-01-01T23:59:60Z",  # leap second
            "2026-01-01 00:00:00Z",  # space instead of T
            "2026-01-01T00:00:00+02:00:30",  # second-level offset
            "2026-01-01T00:00:00+0530",  # no colon
            "2026-01-01T00:00:00+02",  # hour-only offset
            "2026-01-01T00:00:00.Z",  # empty fraction
        )
        for bad in bad_values:
            errors = self.errors([finding(decided_at=bad)])
            self.assertEqual(len(errors), 1, (bad, errors))
            self.assertIn("ledger.jsonl:1", errors[0])
            self.assertIn("decided_at", errors[0])
        for good in ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00z", "2026-01-01T00:00:00+02:00",
                     "2026-01-01T00:00:00.123Z", "2026-01-01T00:00:00.123456789-05:30"):
            self.assertEqual(self.errors([finding(decided_at=good)]), [])
        errors = self.errors([BASE_ESCAPED, dict(BASE_ESCAPED, defect_ref="https://example.com/issues/1", recorded_at="soon")])
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("ledger.jsonl:2", errors[0])
        self.assertIn("recorded_at", errors[0])
        self.assertTrue(self.errors([finding(), decision(decided_at="later")]))

    def test_links_only_allowed_with_matching_outcome(self):
        self.assertTrue(self.errors([finding(deferred_issue="#9101")]))
        self.assertTrue(self.errors([finding(outcome="INVALID", duplicate_of=ref(1))]))
        errors = self.errors([finding(), finding(finding_ref=ref(2), outcome="VALID_DEFERRED", deferred_issue="#1", duplicate_of=ref(1))])
        self.assertEqual(len(errors), 1, errors)
        self.assertTrue(self.errors([finding(), decision(deferred_issue="#9101")]))
        self.assertTrue(self.errors([finding(), decision(duplicate_of=ref(1))]))

    def test_actor_fields_need_a_non_whitespace_character(self):
        for bad in ("", "   "):
            self.assertTrue(self.errors([finding(decided_by=bad)]), bad)
            self.assertTrue(self.errors([dict(BASE_ESCAPED, recorded_by=bad)]), bad)
            self.assertTrue(self.errors([finding(), decision(decided_by=bad)]), bad)

    def test_json_no_data_marker(self):
        def run(lines):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(review_metrics.main(["--ledger", str(LedgerFile(self, lines).path), "--json"]), 0)
            return json.loads(out.getvalue())

        self.assertIs(run([])["no_data"], True)
        self.assertIs(run([finding(outcome_status="PROPOSED")])["no_data"], True)
        self.assertIs(run([BASE_ESCAPED])["no_data"], True)
        self.assertIs(run([finding()])["no_data"], False)
        self.assertIs(run([finding(outcome_status="PROPOSED"), decision()])["no_data"], False)


class ValidationTests(unittest.TestCase):
    def errors(self, lines):
        return validate_ledger(LedgerFile(self, lines).path)

    def test_fixture_and_committed_ledger_validate(self):
        self.assertEqual(validate_ledger(FIXTURE), [])
        self.assertTrue(DEFAULT_LEDGER.is_file())
        self.assertEqual(validate_ledger(DEFAULT_LEDGER), [])

    def test_repository_validation_includes_ledger(self):
        self.assertEqual(validate_repository(ROOT), [])
        # Prove the ledger is part of the CI validation path: a bad ledger in a copy of the tree fails it.
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(ROOT / ".agents", root / ".agents")
            shutil.copytree(ROOT / "docs", root / "docs")
            for extra in ("orchestration", "knowledge"):
                if (ROOT / extra).exists():
                    shutil.copytree(ROOT / extra, root / extra)
            (root / "docs/metrics/review-findings.v1.jsonl").write_text(json.dumps(finding(outcome="MAYBE")) + "\n", encoding="utf-8")
            errors = [e for e in validate_repository(root) if "review ledger" in e]
        # The one-line copy also breaks the pinned legacy prefix (issue #75), so there are two
        # errors; assert each by content instead of counting one error at ":1".
        self.assertEqual(len(errors), 2, errors)
        outcome = [e for e in errors if "MAYBE" in e]
        prefix = [e for e in errors if "legacy prefix modified" in e]
        self.assertEqual((len(outcome), len(prefix)), (1, 1), errors)
        self.assertIn("review-findings.v1.jsonl:1", outcome[0])

    def test_empty_ledger_is_valid(self):
        self.assertEqual(self.errors([]), [])

    def test_missing_outcome_rejected_and_names_record(self):
        errors = self.errors([finding(), finding(outcome=..., finding_ref="https://example.com/pr/9100#c2")])
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("ledger.jsonl:2", errors[0])
        self.assertIn("outcome", errors[0])

    def test_unknown_outcome_rejected_and_names_record(self):
        errors = self.errors([finding(outcome="MAYBE")])
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("ledger.jsonl:1", errors[0])
        self.assertIn("outcome", errors[0])

    def test_invalid_json_line_rejected_with_line_number(self):
        errors = self.errors([finding(), "{not json"])
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("ledger.jsonl:2", errors[0])
        self.assertIn("invalid JSON", errors[0])

    def test_unknown_record_type_and_extra_property_rejected(self):
        self.assertTrue(self.errors([{"record_type": "mystery"}]))
        errors = self.errors([finding(surprise=1)])
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("ledger.jsonl:1", errors[0])

    def test_deferred_requires_issue_link(self):
        errors = self.errors([finding(outcome="VALID_DEFERRED")])
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("deferred_issue", errors[0])
        self.assertEqual(self.errors([finding(outcome="VALID_DEFERRED", deferred_issue="#9101")]), [])
        self.assertEqual(self.errors([finding(outcome="VALID_DEFERRED", deferred_issue="https://example.com/issues/9101")]), [])

    def test_duplicate_requires_duplicate_of_pointing_to_earlier_finding(self):
        dup = finding(outcome="DUPLICATE", finding_ref="https://example.com/pr/9100#c2")
        errors = self.errors([finding(), dup])
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("duplicate_of", errors[0])
        ok = dict(dup, duplicate_of="https://example.com/pr/9100#c1")
        self.assertEqual(self.errors([finding(), ok]), [])
        # Pointing at a finding_ref that does not exist (or only appears later) is rejected.
        dangling = dict(dup, duplicate_of="https://example.com/pr/9100#nope")
        errors = self.errors([finding(), dangling])
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("ledger.jsonl:2", errors[0])
        self.assertIn("earlier finding_ref", errors[0])

    def test_duplicate_finding_ref_across_findings_rejected(self):
        errors = self.errors([finding(), finding(reviewer="adversarial_verifier")])
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("ledger.jsonl:2", errors[0])
        self.assertIn("duplicate finding_ref", errors[0])

    def test_outcome_status_and_reviewer_enums_enforced(self):
        self.assertTrue(self.errors([finding(outcome_status="MAYBE")]))
        self.assertTrue(self.errors([finding(reviewer="coderabbit")]))
        self.assertEqual(self.errors([finding(reviewer="other", reviewer_detail="example-tool")]), [])

    def test_bounded_summary_and_round_minimum(self):
        self.assertTrue(self.errors([finding(summary="x" * 281)]))
        self.assertTrue(self.errors([finding(review_round=0)]))

    def test_escaped_defect_record(self):
        self.assertEqual(self.errors([BASE_ESCAPED, dict(BASE_ESCAPED, defect_ref="https://example.com/issues/9201", introduced_by_pr=9100)]), [])
        bad = {k: v for k, v in BASE_ESCAPED.items() if k != "evidence"}
        errors = self.errors([bad])
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("evidence", errors[0])


if __name__ == "__main__":
    unittest.main()
