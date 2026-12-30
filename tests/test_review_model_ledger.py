"""Issue #75: every new review finding records the exact model and effort; metrics split by model.

Offline and deterministic: synthetic temp ledgers, plus read-only checks of the committed ledger.
New-rule tests pass an explicit Cutover so they do not depend on the real ledger's length.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from tests.test_review_metrics import BASE_ESCAPED, ROOT, LedgerFile, decision, finding
from tools import review_metrics
from tools.review_ledger import (
    DEFAULT_LEDGER, LEGACY_LINES, LEGACY_PREFIX_SHA256, NO_CUTOVER, REPO_CUTOVER, Cutover,
    default_cutover, prefix_digest, read_ledger, token_problem, validate_ledger,
)
from tools.validate_contracts import validate_repository

PINNED_DIGEST = "8f7d410bcef1009a666edc74889c44c8e797da0d21b7520d1d21e78394237019"
ALL_NEW = Cutover(0, None)
MISSING = ...  # finding(model=...) drops the key


def ref(n: int) -> str:
    return f"https://example.com/pr/9100#c{n}"


def new_finding(n: int = 1, **overrides):
    """A compliant new finding by the Verifier; override fields to break one rule."""
    fields = {"reviewer": "adversarial_verifier", "model": "claude-opus-5-5", "effort": "high", "finding_ref": ref(n)}
    fields.update(overrides)
    return finding(**fields)


def errors_for(test: unittest.TestCase, lines, cutover=ALL_NEW):
    return validate_ledger(LedgerFile(test, lines).path, cutover=cutover)


class NewFindingRuleTests(unittest.TestCase):
    def assert_rejects(self, record, field):
        errors = errors_for(self, [record])
        self.assertTrue(errors, f"{field}={record.get(field, MISSING)!r} was accepted")
        self.assertTrue(any(f": {field}:" in e or f"'{field}'" in e for e in errors), errors)
        self.assertTrue(all(e.startswith("ledger.jsonl:1:") for e in errors), errors)

    def test_valid_new_findings_pass(self):
        lines = [
            new_finding(1),
            new_finding(2, effort="unknown"),  # effort may be unknown for the Verifier too
            new_finding(3, reviewer="codex", model="unknown", effort="unknown"),
            new_finding(4, reviewer="other", reviewer_detail="example-tool", model="unknown", effort="unknown"),
            new_finding(5, reviewer="codex", model="gpt-5.2-codex", effort="xhigh"),
        ]
        self.assertEqual(errors_for(self, lines), [])

    def test_model_sweep_rejects_every_unusable_value(self):
        values = [MISSING, None, "", " ", "  x1", "x1 ", "x1\n", "unknown\n", "Unknown", "UNKNOWN", "null", "none",
                  "n/a", "latest", 123, ["x1"], "x" * 101, "claude-opus-5-5\n", "Claude-Opus-5-5", "claude opus 5"]
        for value in values:
            with self.subTest(model=value):
                self.assert_rejects(new_finding(reviewer="codex", model=value), "model")

    def test_effort_sweep_rejects_every_unusable_value(self):
        values = [MISSING, None, "", " ", "x ", "high\n", "unknown\n", "Unknown", "null", "none", "n/a", "latest",
                  "unknown-2", "unknown1", "1", 5, ["high"], "h" * 101]
        for value in values:
            with self.subTest(effort=value):
                self.assert_rejects(new_finding(effort=value), "effort")

    def test_bare_names_rejected_and_exact_ids_accepted_for_every_reviewer(self):
        details = {"reviewer_detail": "example-tool"}
        for reviewer in ("adversarial_verifier", "codex", "other"):
            for model in ("claude-opus", "codex", "gpt"):
                with self.subTest(reviewer=reviewer, model=model):
                    self.assert_rejects(new_finding(reviewer=reviewer, model=model, **details), "model")
            for model in ("claude-opus-5-5", "gpt-5.2-codex"):
                with self.subTest(reviewer=reviewer, model=model):
                    self.assertEqual(errors_for(self, [new_finding(reviewer=reviewer, model=model, **details)]), [])

    def test_unknown_model_only_for_codex_and_other(self):
        for reviewer, allowed in (("codex", True), ("other", True), ("adversarial_verifier", False)):
            with self.subTest(reviewer=reviewer):
                record = new_finding(reviewer=reviewer, model="unknown", reviewer_detail="example-tool")
                if allowed:
                    self.assertEqual(errors_for(self, [record]), [])
                else:
                    self.assert_rejects(record, "model")

    def test_reviewer_cannot_dodge_the_unknown_rule_with_a_bad_reviewer_value(self):
        # The reviewer field is self-declared, but the schema enum keeps it to three values.
        self.assertTrue(errors_for(self, [new_finding(reviewer="verifier", model="unknown")]))

    def test_placeholder_models_with_digits_are_rejected_for_every_reviewer(self):
        values = ["unknown-2", "unknown1", "tbd-1", "latest-4", "none0", "0", "1", "claude-opus-latest-1",
                  "un-known1", "gpt-null-5", "default-2", "auto.3", "na1", "unknown_1", "unknownv2", "tbd_2",
                  "latest_4", "unknown-v2", "none_v0"]
        for reviewer in ("adversarial_verifier", "codex", "other"):
            for value in values:
                with self.subTest(reviewer=reviewer, model=value):
                    self.assert_rejects(new_finding(reviewer=reviewer, model=value, reviewer_detail="example-tool"), "model")

    def test_real_model_ids_with_placeholder_lookalike_letters_still_pass(self):
        for value in ("gpt-5-nano", "claude-opus-5-5", "claude-fable-5-2", "gpt-5.2-codex", "o4-mini", "gemini-2.5-pro"):
            with self.subTest(model=value):
                self.assertIsNone(token_problem(value, need_digit=True, allow_unknown=False))

    def test_token_problem_rule_directly(self):
        self.assertIsNone(token_problem("claude-opus-5-5", need_digit=True, allow_unknown=False))
        self.assertIsNone(token_problem("unknown", need_digit=True, allow_unknown=True))
        self.assertIsNotNone(token_problem("unknown", need_digit=True, allow_unknown=False))
        self.assertIsNone(token_problem("high", need_digit=False, allow_unknown=True))
        self.assertIsNotNone(token_problem("high", need_digit=True, allow_unknown=True))
        self.assertIsNotNone(token_problem("unknown1", need_digit=False, allow_unknown=True))

    def test_other_reviewer_requires_a_clean_reviewer_detail(self):
        for value in [MISSING, None, "", " ", " x", "x ", 5]:
            with self.subTest(reviewer_detail=value):
                record = new_finding(reviewer="other", model="unknown", reviewer_detail=value)
                self.assert_rejects(record, "reviewer_detail")
        for reviewer in ("codex", "adversarial_verifier"):
            self.assertEqual(errors_for(self, [new_finding(reviewer=reviewer)]), [])

    def test_new_rule_does_not_reach_decisions_or_escaped_defects(self):
        lines = [new_finding(1), decision(finding_ref=ref(1), outcome="INVALID"), BASE_ESCAPED]
        self.assertEqual(errors_for(self, lines), [])

    def test_self_declared_old_records_still_fail(self):
        old = "2020-01-01T00:00:00Z"
        for extra in ({"decided_at": old}, {"schema_version": 1}, {"legacy": True}, {"cutover": "v1"}):
            with self.subTest(extra=extra):
                errors = errors_for(self, [finding(model=MISSING, **extra)])
                self.assertTrue(any("model" in e for e in errors), errors)


class RecordTypeEvasionTests(unittest.TestCase):
    def test_a_new_finding_cannot_dodge_the_rule_by_dropping_or_mangling_record_type(self):
        for value in [MISSING, None, "", "Finding", "findings", 1, ["finding"]]:
            with self.subTest(record_type=value):
                self.assertTrue(errors_for(self, [new_finding(model=MISSING, record_type=value)]))
                self.assertTrue(errors_for(self, [new_finding(record_type=value)]), "also invalid with a good model")


class CutoverPositionTests(unittest.TestCase):
    def legacy(self, n: int, kind: str):
        if kind == "absent":
            return finding(finding_ref=ref(n), model=MISSING)
        if kind == "null":
            return finding(finding_ref=ref(n), model=None)
        return finding(finding_ref=ref(n), reviewer="adversarial_verifier", model="claude-opus")

    def test_only_lines_after_the_cutover_are_held_to_the_new_rule(self):
        legacy = [self.legacy(i, kind) for i, kind in enumerate(["absent", "null", "bare"], start=1)]
        lines = legacy + [new_finding(4), finding(finding_ref=ref(5), model=None), new_finding(6)]
        errors = errors_for(self, lines, Cutover(3, None))
        self.assertTrue(errors)
        self.assertTrue(all(e.startswith("ledger.jsonl:5:") for e in errors), errors)

    def test_boundary_is_exact(self):
        lines = [finding(finding_ref=ref(1), model=None), finding(finding_ref=ref(2), model=None)]
        self.assertEqual(errors_for(self, lines, Cutover(2, None)), [])
        errors = errors_for(self, lines, Cutover(1, None))
        self.assertTrue(errors and all(e.startswith("ledger.jsonl:2:") for e in errors), errors)
        self.assertTrue(errors_for(self, lines, Cutover(0, None)))

    def test_no_cutover_keeps_every_line_legacy(self):
        self.assertEqual(errors_for(self, [finding(model=None)], NO_CUTOVER), [])


class LegacyPrefixDigestTests(unittest.TestCase):
    """The real ledger ends with decisions, so position alone cannot see an insertion into the prefix."""

    def setUp(self):
        self.legacy = [new_finding(1, model="claude-opus"), new_finding(2, model="claude-opus"), new_finding(3, model="claude-opus"),
                       decision(finding_ref=ref(1)), decision(finding_ref=ref(2)),
                       decision(finding_ref=ref(3)), decision(finding_ref=ref(1), outcome="INVALID")]
        self.n = len(self.legacy)
        text = [json.dumps(r) for r in self.legacy]
        self.digest = prefix_digest(text, self.n)

    def check(self, lines, with_digest=True):
        cut = Cutover(self.n, self.digest if with_digest else None)
        return errors_for(self, [json.dumps(r) if isinstance(r, dict) else r for r in lines], cut)

    def test_unmodified_prefix_passes_and_appended_compliant_finding_passes(self):
        self.assertEqual(self.check(self.legacy), [])
        self.assertEqual(self.check(self.legacy + [new_finding(9)]), [])
        self.assertTrue(self.check(self.legacy + [new_finding(9, model=MISSING)]))

    def test_insertions_into_the_prefix_are_invisible_to_position_but_caught_by_digest(self):
        for count in (1, 2, 3):
            inserted = [finding(finding_ref=ref(100 + i), model=MISSING) for i in range(count)]
            lines = self.legacy[:1] + inserted + self.legacy[1:]
            with self.subTest(count=count):
                self.assertEqual(self.check(lines, with_digest=False), [], "position alone should miss this")
                errors = self.check(lines)
                self.assertTrue(any("legacy prefix modified" in e for e in errors), errors)

    def test_blank_lines_count_for_position_and_digest(self):
        text = [json.dumps(r) for r in self.legacy]
        with_blank = text[:1] + [""] + text[1:]
        errors = errors_for(self, with_blank, Cutover(self.n, self.digest))
        self.assertTrue(any("legacy prefix modified" in e for e in errors), errors)
        # Trailing blank lines after the prefix leave the prefix alone.
        self.assertEqual(errors_for(self, text + ["", ""], Cutover(self.n, self.digest)), [])

    def test_edit_delete_reorder_and_truncate_are_caught(self):
        edited = [dict(r) for r in self.legacy]
        edited[0]["reviewer_severity"] = "P0"
        swapped = self.legacy[:]
        swapped[3], swapped[4] = swapped[4], swapped[3]
        cases = {"edit": edited, "delete": self.legacy[:3] + self.legacy[4:], "reorder": swapped, "truncate": self.legacy[:-2]}
        for name, lines in cases.items():
            with self.subTest(case=name):
                self.assertTrue(any("legacy prefix modified" in e for e in self.check(lines)), name)

    def test_crlf_and_lf_copies_give_the_same_result(self):
        text = "".join(json.dumps(r) + "\n" for r in self.legacy)
        with tempfile.TemporaryDirectory() as tmp:
            lf, crlf = Path(tmp) / "lf.jsonl", Path(tmp) / "crlf.jsonl"
            lf.write_bytes(text.encode())
            crlf.write_bytes(text.replace("\n", "\r\n").encode())
            cut = Cutover(self.n, self.digest)
            self.assertEqual(validate_ledger(lf, cutover=cut), [])
            self.assertEqual(validate_ledger(crlf, cutover=cut), [])


class RealLedgerBindingTests(unittest.TestCase):
    def real_lines(self):
        return DEFAULT_LEDGER.read_text(encoding="utf-8").splitlines()

    def test_pinned_digest_is_the_reviewed_literal_and_matches_the_committed_ledger(self):
        self.assertEqual(LEGACY_PREFIX_SHA256, PINNED_DIGEST)
        self.assertEqual(hashlib.sha256("\n".join(self.real_lines()[:70]).encode("utf-8")).hexdigest(), PINNED_DIGEST)
        self.assertEqual(LEGACY_LINES, 70)
        self.assertEqual(REPO_CUTOVER, Cutover(70, PINNED_DIGEST))

    def test_committed_ledger_validates_by_default_and_is_bound_to_the_rule(self):
        lines = self.real_lines()
        self.assertGreaterEqual(len(lines), LEGACY_LINES)
        self.assertEqual(validate_ledger(DEFAULT_LEDGER), [])
        self.assertEqual(default_cutover(DEFAULT_LEDGER, lines), REPO_CUTOVER)

    def test_path_spellings_of_the_committed_ledger_resolve_to_the_rule(self):
        spelled = DEFAULT_LEDGER.parent.parent / "metrics" / ".." / "metrics" / DEFAULT_LEDGER.name
        self.assertNotEqual(str(spelled), str(DEFAULT_LEDGER))
        self.assertEqual(default_cutover(spelled, []), REPO_CUTOVER)

    def test_unrelated_temp_path_gets_no_cutover(self):
        path = LedgerFile(self, [finding(model=None)]).path
        self.assertEqual(default_cutover(path, path.read_text().splitlines()), NO_CUTOVER)
        self.assertEqual(validate_ledger(path), [])

    def copy_with(self, extra, lines=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "copy.jsonl"
        body = "\n".join(self.real_lines() if lines is None else lines) + "\n"
        path.write_text(body + "".join(json.dumps(r) + "\n" for r in extra), encoding="utf-8")
        return path

    def test_exact_copy_at_any_path_gets_the_rule_by_content(self):
        path = self.copy_with([])
        self.assertEqual(default_cutover(path, path.read_text().splitlines()), REPO_CUTOVER)
        bad = self.copy_with([finding(finding_ref=ref(900), model=MISSING)])
        errors = validate_ledger(bad)
        self.assertTrue(errors and all(e.startswith("copy.jsonl:71:") for e in errors), errors)
        self.assertEqual(validate_ledger(self.copy_with([new_finding(901)])), [])

    def test_modified_copy_elsewhere_is_not_the_committed_ledger(self):
        lines = self.real_lines()
        lines[1:1] = [json.dumps(finding(finding_ref=ref(902), model=MISSING))]
        path = self.copy_with([], lines)
        self.assertEqual(default_cutover(path, lines), NO_CUTOVER)
        # Documented limit: only the committed path and CI are guarded against prefix edits.
        self.assertEqual(validate_ledger(path), [])
        self.assertTrue(any("legacy prefix modified" in e for e in validate_ledger(path, cutover=REPO_CUTOVER)))
        self.assertTrue(any("legacy prefix modified" in e for e in validate_ledger(self.copy_with([], lines[:50]), cutover=REPO_CUTOVER)))

    def test_repository_validation_applies_the_rule_to_the_committed_ledger_path(self):
        self.assertEqual(validate_repository(ROOT), [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for part in (".agents", "docs", "orchestration", "knowledge"):
                if (ROOT / part).exists():
                    shutil.copytree(ROOT / part, root / part)
            ledger = root / "docs/metrics/review-findings.v1.jsonl"
            real = ledger.read_text(encoding="utf-8")
            ledger.write_text(real + json.dumps(new_finding(903)) + "\n", encoding="utf-8")
            self.assertEqual([e for e in validate_repository(root) if "review ledger" in e], [])
            ledger.write_text(real + json.dumps(finding(finding_ref=ref(904), model=MISSING)) + "\n", encoding="utf-8")
            errors = [e for e in validate_repository(root) if "review ledger" in e]
            self.assertTrue(errors and all(":71:" in e for e in errors), errors)
            ledger.write_text(json.dumps(finding(outcome="MAYBE")) + "\n", encoding="utf-8")
            errors = [e for e in validate_repository(root) if "review ledger" in e]
            self.assertEqual(len(errors), 2, errors)
            self.assertEqual(sum("legacy prefix modified" in e for e in errors), 1, errors)
            self.assertEqual(sum("MAYBE" in e for e in errors), 1, errors)
            (root / ".agents/schemas/review-finding.v2.schema.json").unlink()
            self.assertTrue(any("missing schema" in e and "v2" in e for e in validate_repository(root)))


class MainEndToEndTests(unittest.TestCase):
    def run_main(self, lines, cutover):
        path = LedgerFile(self, lines).path
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = review_metrics.main(["--ledger", str(path)], cutover=cutover)
        return code, out.getvalue(), err.getvalue()

    def test_invalid_new_finding_exits_one_and_names_the_line(self):
        code, out, err = self.run_main([new_finding(1), new_finding(2, model=MISSING)], ALL_NEW)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("ledger.jsonl:2", err)
        self.assertNotIn("ledger.jsonl:1:", err)

    def test_valid_new_finding_exits_zero(self):
        code, out, _ = self.run_main([new_finding(1)], ALL_NEW)
        self.assertEqual(code, 0)
        self.assertIn("claude-opus-5-5", out)

    def test_modified_prefix_exits_one(self):
        lines = [new_finding(1), new_finding(2)]
        digest = prefix_digest([json.dumps(r) for r in lines], 2)
        self.assertEqual(self.run_main(lines, Cutover(2, digest))[0], 0)
        code, _, err = self.run_main([lines[0], dict(lines[1], reviewer_severity="P0")], Cutover(2, digest))
        self.assertEqual(code, 1)
        self.assertIn("legacy prefix modified", err)

    def test_default_cutover_for_an_unrelated_temp_path_is_none(self):
        self.assertEqual(self.run_main([finding(model=None)], None)[0], 0)


def metrics(test, lines):
    path = LedgerFile(test, lines).path
    errors = validate_ledger(path, cutover=NO_CUTOVER)
    test.assertEqual(errors, [])
    records, _ = read_ledger(path, cutover=NO_CUTOVER)
    return review_metrics.compute_metrics([r for _, r in records])


def verifier(n, model, outcome="VALID_FIXED", **extra):
    return finding(finding_ref=ref(n), reviewer="adversarial_verifier", model=model, outcome=outcome, **extra)


def kinds(result, reviewer=None):
    return sorted(w["kind"] for w in result["warnings"] if reviewer in (None, w["reviewer"]))


class ModelMetricsTests(unittest.TestCase):
    def test_two_versioned_models_give_two_rows_and_one_mixed_model_warning(self):
        lines = [verifier(1, "claude-opus-5-5"), verifier(2, "claude-opus-5-5"), verifier(3, "claude-opus-5-5"),
                 verifier(4, "claude-opus-5-5", "INVALID"), verifier(5, "claude-opus-5-6"),
                 verifier(6, "claude-opus-5-6", "INVALID"), verifier(7, "claude-opus-5-6", "INVALID")]
        result = metrics(self, lines)
        rows = {r["model"]: r for r in result["reviewers"]["adversarial_verifier"]["by_model"]}
        self.assertEqual(sorted(rows), ["claude-opus-5-5", "claude-opus-5-6"])
        self.assertEqual(rows["claude-opus-5-5"]["precision"], {"numerator": 3, "denominator": 4, "percent": 75.0})
        self.assertEqual(rows["claude-opus-5-6"]["precision"], {"numerator": 1, "denominator": 3, "percent": 33.3})
        self.assertEqual(result["reviewers"]["adversarial_verifier"]["precision"]["denominator"], 7)  # pooled unchanged
        self.assertEqual(kinds(result), ["mixed_model"])
        text = review_metrics.render_text(result)
        self.assertEqual(text.count("[mixed_model]"), 1)
        self.assertIn("claude-opus-5-5, claude-opus-5-6", text)

    def test_single_model_has_one_row_and_no_warning(self):
        result = metrics(self, [verifier(1, "claude-opus-5-5"), verifier(2, "claude-opus-5-5")])
        self.assertEqual(len(result["reviewers"]["adversarial_verifier"]["by_model"]), 1)
        self.assertEqual(result["warnings"], [])

    def test_legacy_plus_new_is_a_note_not_a_model_change(self):
        result = metrics(self, [verifier(1, "claude-opus"), verifier(2, "claude-opus-5-5")])
        self.assertEqual(kinds(result), ["legacy_vs_new"])
        warning = result["warnings"][0]
        self.assertEqual(warning["severity"], "NOTE")
        self.assertIn("cannot be shown to be the same model; pooled precision may mix models", warning["message"])
        self.assertNotIn("not by itself a model change", warning["message"])

    def test_codex_not_recorded_and_unknown_are_distinct_rows(self):
        lines = [finding(finding_ref=ref(1), model=None), finding(finding_ref=ref(2), model="unknown")]
        result = metrics(self, lines)
        labels = [r["model"] for r in result["reviewers"]["codex"]["by_model"]]
        self.assertEqual(labels, ["(not recorded)", "unknown"])
        self.assertEqual(kinds(result), ["legacy_vs_new", "unknown_model"])
        caveat = next(w for w in result["warnings"] if w["kind"] == "unknown_model")
        self.assertIn("cannot be detected", caveat["message"])

    def test_unknown_alone_still_carries_the_caveat(self):
        result = metrics(self, [finding(model="unknown")])
        self.assertEqual(kinds(result), ["unknown_model"])

    def test_two_versioned_models_plus_legacy_give_both_kinds(self):
        result = metrics(self, [verifier(1, "claude-opus"), verifier(2, "claude-opus-5-5"), verifier(3, "claude-opus-5-6")])
        self.assertEqual(kinds(result), ["legacy_vs_new", "mixed_model"])

    def test_placeholder_like_label_with_digits_is_not_versioned(self):
        # Recorded history can hold anything; a label like unknown-2 must not count as a real version.
        result = metrics(self, [verifier(1, "unknown-2"), verifier(2, "claude-opus-5-5")])
        self.assertNotIn("mixed_model", kinds(result))

    def test_mixed_effort_warns_without_adding_rows_and_unknown_effort_does_not(self):
        base = [verifier(1, "claude-opus-5-5", effort="high"), verifier(2, "claude-opus-5-5", effort="max")]
        result = metrics(self, base)
        self.assertEqual(kinds(result), ["mixed_effort"])
        self.assertEqual(len(result["reviewers"]["adversarial_verifier"]["by_model"]), 1)
        quiet = metrics(self, [verifier(1, "claude-opus-5-5", effort="high"), verifier(2, "claude-opus-5-5", effort="unknown"),
                               verifier(3, "claude-opus-5-5")])
        self.assertEqual(quiet["warnings"], [])

    def test_zero_denominator_row_prints_no_data_and_proposed_findings_do_not_count(self):
        lines = [verifier(1, "claude-opus-5-5", outcome_status="PROPOSED"), verifier(2, "claude-opus-5-6", "UNKNOWN")]
        result = metrics(self, lines)
        rows = {r["model"]: r for r in result["reviewers"]["adversarial_verifier"]["by_model"]}
        self.assertEqual(rows["claude-opus-5-5"]["confirmed"], 0)
        self.assertEqual(kinds(result), ["mixed_model"])  # warnings count every recorded finding
        text = review_metrics.render_text(result)
        self.assertEqual(text.count("precision no data"), 3)  # pooled line plus two rows

    def test_other_stays_pooled_but_rows_and_warnings_split_by_reviewer_detail(self):
        def other(n, detail, model):
            return finding(finding_ref=ref(n), reviewer="other", reviewer_detail=detail, model=model)
        lines = [other(1, "tool-a", "tool-a-1"), other(2, "tool-b", "tool-b-2"), other(3, "tool-a", "tool-a-1")]
        result = metrics(self, lines)
        entry = result["reviewers"]["other"]
        self.assertEqual(entry["total_findings"], 3)  # pooled row and key unchanged
        self.assertEqual(sorted(result["reviewers"]), ["other"])
        self.assertEqual([(r["reviewer_detail"], r["model"], r["total_findings"]) for r in entry["by_model"]],
                         [("tool-a", "tool-a-1", 2), ("tool-b", "tool-b-2", 1)])
        self.assertEqual(result["warnings"], [], "different tools are not a model change")
        changed = metrics(self, lines + [other(4, "tool-a", "tool-a-2")])
        self.assertEqual([(w["kind"], w["reviewer_detail"]) for w in changed["warnings"]], [("mixed_model", "tool-a")])

    def test_other_without_detail_is_labelled_not_recorded(self):
        result = metrics(self, [finding(reviewer="other", model=None)])
        self.assertEqual(result["reviewers"]["other"]["by_model"][0]["reviewer_detail"], "(not recorded)")

    def test_json_output_has_warnings_and_by_model(self):
        path = LedgerFile(self, [verifier(1, "claude-opus-5-5"), verifier(2, "claude-opus-5-6")]).path
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(review_metrics.main(["--ledger", str(path), "--json"]), 0)
        data = json.loads(out.getvalue())
        self.assertEqual([w["kind"] for w in data["warnings"]], ["mixed_model"])
        self.assertEqual(len(data["reviewers"]["adversarial_verifier"]["by_model"]), 2)

    def test_legacy_prefix_of_the_committed_ledger_reports_no_warnings(self):
        # Lines 1-70 only: later legitimate model changes append to the live ledger and must not fail CI.
        records, errors = read_ledger(DEFAULT_LEDGER)
        self.assertEqual(errors, [])
        legacy = [r for number, r in records if number <= LEGACY_LINES]
        self.assertTrue(legacy)
        result = review_metrics.compute_metrics(legacy)
        self.assertEqual(result["warnings"], [])
        self.assertEqual(sorted(result["reviewers"]), ["adversarial_verifier", "codex"])
        rows = {name: [r["model"] for r in entry["by_model"]] for name, entry in result["reviewers"].items()}
        self.assertEqual(rows, {"adversarial_verifier": ["claude-opus"], "codex": ["(not recorded)"]})


if __name__ == "__main__":
    unittest.main()
