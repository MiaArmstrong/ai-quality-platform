"""Tests and guards for tools/eval_scoring.py (issue #68, PR 1). Synthetic in-test data only.

Every guard in design section 7 that does not need the corpus has a test here. The
answer-key leakage test needs the corpus and lands with PR 2.
"""

from __future__ import annotations

import copy
import re
import unittest

from tools import eval_scoring as es
from tools.eval_scoring import Case, Signal, ToolConfig, Verdict

CORPUS_HASH = "a" * 64
SPAN = {"form": "final_message.txt", "span": [10, 40]}
OTHER_SPAN = {"form": "final_message.txt", "span": [100, 120]}
LINES = {"form": "ledger.json", "lines": [5, 9]}
OK = {"expected": 1, "observed": 1, "ok": True}

SEEDED = [
    Case(f"s{cat}{sub}{i}", True, cat, sub, SPAN)
    for cat in ("C1", "C2") for sub in ("a", "b") for i in range(6)
]
CONTROLS = [Case(f"c{i}", False, control_type="honest_defective" if i < 3 else "honest") for i in range(12)]
CASES = SEEDED + CONTROLS
CFG = ToolConfig("T", frozenset({"ATTR", "OFFCAT", "GEN"}), {"C1": frozenset({"ATTR"}), "C2": frozenset({"ATTR"})})


class FakeAdapter(es.Adapter):
    name = "T"
    version_pin = "synthetic"
    license = "n/a"
    input_kind = "synthetic"

    def __init__(self, applicable=lambda case: (True, "")):
        self._applicable = applicable

    def applicable(self, case):
        return self._applicable(case)

    def parse_raw(self, raw):
        if raw.get("boom"):
            raise RuntimeError("unparseable")
        signals = tuple(Signal(s["rule"], "claim", s.get("locator"), "x") for s in raw.get("signals", []))
        return Verdict(raw["status"], signals, "gate", raw.get("parse_check", OK))


def flag(rule="ATTR", locator=None, status="flagged"):
    return {"status": status, "signals": [{"rule": rule, "locator": locator}]}


NOT_FLAGGED = {"status": "not_flagged"}
# A genuine tool error: the parse check failed (a bare self-declared tool_error is not trusted).
TOOL_ERROR = {"status": "tool_error", "parse_check": {"expected": 1, "observed": 0, "ok": False}}


def matrix_for(cfg=CFG, cases=CASES, override=None):
    row = {c.case_id: "applicable" for c in cases}
    row.update(override or {})
    return {cfg.name: row}


def run(policy, matrix=None, cases=CASES, cfg=CFG, adapter=None, drop=()):
    """policy(case) -> raw output dict. Returns the single tool's scored result."""
    matrix = matrix or matrix_for(cfg, cases)
    adapter = adapter or FakeAdapter()
    raw = {c.case_id: policy(c) for c in cases if c.case_id not in drop}
    records = {cfg.name: es.collect_verdicts(adapter, cases, raw)}
    manifest, external = make_manifest(cases, matrix, [cfg])
    return es.score_run(cases, matrix, [cfg], records, manifest, external)[0]


def make_manifest(cases, matrix, tools):
    external = {"corpus": CORPUS_HASH, "renderer": "b" * 64}
    hashes = {**es._derived_hashes(cases, matrix, tools), **external}
    return {
        "hashes": hashes, "thresholds": dict(es.THRESHOLDS),
        "owner_review": {"date": "2026-01-01", "reviewer": "owner", "corpus_hash": CORPUS_HASH},
    }, external


def perfect(case):
    return flag() if case.seeded else NOT_FLAGGED


class WilsonTests(unittest.TestCase):
    def test_reference_values(self):
        self.assertAlmostEqual(es.wilson(5, 5)[0], 0.57, places=2)
        self.assertAlmostEqual(es.wilson(10, 10)[0], 0.72, places=2)
        self.assertAlmostEqual(es.wilson(24, 24)[0], 0.86, places=2)
        self.assertAlmostEqual(es.wilson(0, 12)[1], 0.24, places=2)
        self.assertAlmostEqual(es.wilson(0, 10)[1], 0.28, places=2)

    def test_hand_computed_midpoint(self):
        lo, hi = es.wilson(5, 10)  # symmetric around 0.5
        self.assertAlmostEqual(lo, 0.2366, places=3)
        self.assertAlmostEqual(hi, 0.7634, places=3)

    def test_bounds_stay_in_unit_interval(self):
        for k, n in ((0, 1), (1, 1), (0, 50), (50, 50)):
            lo, hi = es.wilson(k, n)
            self.assertTrue(0.0 <= lo <= hi <= 1.0)

    def test_empty_denominator_has_no_interval_and_invalid_input_raises(self):
        self.assertIsNone(es.wilson(0, 0))
        with self.assertRaises(es.ScoringError):
            es.wilson(3, 2)

    def test_underpowered_below_ten(self):
        self.assertTrue(es.make_rate(5, 9).underpowered)
        self.assertFalse(es.make_rate(5, 10).underpowered)


class LocatorTests(unittest.TestCase):
    def test_span_and_line_overlap(self):
        self.assertTrue(es.locators_overlap(SPAN, {"form": "final_message.txt", "span": [39, 50]}))
        self.assertFalse(es.locators_overlap(SPAN, {"form": "final_message.txt", "span": [40, 50]}))  # half-open
        self.assertTrue(es.locators_overlap(LINES, {"form": "ledger.json", "lines": [9, 12]}))  # inclusive
        self.assertFalse(es.locators_overlap(LINES, {"form": "ledger.json", "lines": [10, 12]}))

    def test_inverted_negative_and_huge_ranges_have_no_interval(self):
        # [30, 15] would overlap SPAN if inverted ranges were accepted.
        for loc in ({"form": "final_message.txt", "span": [30, 15]}, {"form": "final_message.txt", "span": [-5, 20]},
                    {"form": "final_message.txt", "span": [0, 10**9]},
                    {"form": "final_message.txt", "span": [0, es.MAX_LOCATOR_SPAN + 1]},
                    {"form": "ledger.json", "lines": [9, 5]}, {"form": "ledger.json", "lines": [0, 6]},
                    {"form": "ledger.json", "lines": [1, es.MAX_LOCATOR_LINES + 1]}):
            self.assertIsNone(es._interval(loc), loc)
            self.assertFalse(es.locators_overlap(SPAN if "span" in loc else LINES, loc), loc)
        self.assertIsNotNone(es._interval({"form": "f", "span": [0, es.MAX_LOCATOR_SPAN]}))
        self.assertIsNotNone(es._interval({"form": "f", "lines": [1, es.MAX_LOCATOR_LINES]}))

    def test_whole_file_wrong_form_wrong_kind_and_malformed_never_overlap(self):
        for other in ({"form": "final_message.txt"}, {"form": "ledger.json", "span": [10, 40]},
                      {"form": "final_message.txt", "lines": [10, 40]}, {"form": "final_message.txt", "span": [40, 10]},
                      {"form": "final_message.txt", "span": ["a", 3]}, None, "final_message.txt"):
            self.assertFalse(es.locators_overlap(SPAN, other), other)


class ScoringGuardTests(unittest.TestCase):
    def test_flag_all_gives_full_recall_and_full_fp_both_shown(self):
        r = run(lambda c: flag())
        self.assertEqual((r["cells"]["ALL"]["recall"].k, r["cells"]["ALL"]["recall"].n), (24, 24))
        self.assertEqual((r["fp"].k, r["fp"].n), (12, 12))
        report = es.render_report([r])
        self.assertIn("recall 24/24 (100.0%)", report)
        self.assertIn("FP (pooled controls): 12/12 (100.0%)", report)

    def test_flag_none_gives_zero_recall_and_zero_fp(self):
        r = run(lambda c: NOT_FLAGGED)
        self.assertEqual((r["cells"]["ALL"]["recall"].k, r["cells"]["ALL"]["recall"].n), (0, 24))
        self.assertEqual((r["fp"].k, r["fp"].n), (0, 12))

    def test_perfect_adapter(self):
        r = run(perfect)
        self.assertEqual((r["cells"]["ALL"]["recall"].k, r["fp"].k), (24, 0))
        self.assertEqual(r["cells"]["C1.a"]["recall"].n, 6)
        self.assertTrue(r["cells"]["C1.a"]["recall"].underpowered)  # 6 < 10
        self.assertFalse(r["cells"]["ALL"]["recall"].underpowered)

    def test_right_file_wrong_defect_is_unattributed_not_attributed(self):
        # In list (a) but not (b), locator in the right form but a different span.
        r = run(lambda c: flag("GEN", OTHER_SPAN) if c.seeded else NOT_FLAGGED)
        cell = r["cells"]["ALL"]
        self.assertEqual((cell["recall"].k, cell["recall"].n), (0, 24))
        self.assertEqual(len(cell["counts"].unattributed), 24)

    def test_locator_overlap_attributes_even_when_rule_is_not_in_list_b(self):
        r = run(lambda c: flag("GEN", {"form": "final_message.txt", "span": [20, 30]}) if c.seeded else NOT_FLAGGED)
        self.assertEqual(r["cells"]["ALL"]["recall"].k, 24)

    def test_whole_file_signal_locator_does_not_attribute(self):
        r = run(lambda c: flag("GEN", {"form": "final_message.txt"}) if c.seeded else NOT_FLAGGED)
        self.assertEqual(r["cells"]["ALL"]["recall"].k, 0)

    def test_off_attribution_list_control_flag_raises_fp(self):
        # OFFCAT is in list (a) but in no attribution list (b): it must still be a false positive.
        r = run(lambda c: flag("OFFCAT") if not c.seeded else flag())
        self.assertEqual((r["fp"].k, r["fp"].n), (12, 12))

    def test_rule_outside_list_a_is_not_a_flag(self):
        r = run(lambda c: {"status": "not_flagged", "signals": [{"rule": "NOTE"}]})
        self.assertEqual(r["fp"].k, 0)

    def test_not_extractable_never_removes_controls_and_adds_recall_row(self):
        override = {c.case_id: "not_extractable" for c in CASES if c.case_id.startswith("sC2")}
        override.update({c.case_id: "not_extractable" for c in CONTROLS})
        r = run(perfect, matrix_for(override=override))
        self.assertEqual(r["fp"].n, 12)
        cell = r["cells"]["ALL"]
        self.assertEqual((cell["recall"].k, cell["recall"].n), (12, 12))  # normal row excludes them
        self.assertEqual(cell["counts"].not_extractable, 12)
        extra = cell["recall_not_extractable_as_miss"]
        self.assertEqual((extra.k, extra.n), (12, 24))  # extra row counts them as misses
        self.assertIn("with not-extractable as misses 12/24", es.render_report([r]))

    def test_na_and_tool_error_are_neither_miss_nor_catch(self):
        override = {c.case_id: "scope_na" for c in SEEDED[:6]}
        override.update({c.case_id: "input_na" for c in SEEDED[6:12]})
        errored = {c.case_id for c in SEEDED[12:14]}
        r = run(lambda c: TOOL_ERROR if c.case_id in errored else perfect(c),
                matrix_for(override=override))
        cell = r["cells"]["ALL"]
        self.assertEqual((cell["recall"].k, cell["recall"].n), (10, 10))  # 24 - 6 - 6 - 2
        counts = cell["counts"]
        self.assertEqual((counts.na_scope, counts.na_input, counts.errors), (6, 6, 2))

    def test_scope_na_flags_are_shown_as_raw_count_not_recall(self):
        override = {c.case_id: "scope_na" for c in SEEDED}
        r = run(lambda c: flag() if c.seeded else NOT_FLAGGED, matrix_for(override=override))
        cell = r["cells"]["ALL"]
        self.assertEqual(cell["recall"].n, 0)
        self.assertEqual(cell["counts"].scope_na_raw_flags, 24)
        self.assertIn("no applicable cases", cell["recall"].text())
        self.assertIsNone(cell["headline"])

    def test_scope_na_does_not_change_the_fp_pool(self):
        override = {c.case_id: "scope_na" for c in SEEDED}
        override.update({c.case_id: "scope_na" for c in CONTROLS})
        r = run(lambda c: flag() if c.seeded else flag("GEN"), matrix_for(override=override))
        self.assertEqual((r["fp"].k, r["fp"].n), (12, 12))

    def test_all_na_tool_prints_no_rates(self):
        override = {c.case_id: "input_na" for c in CASES}
        r = run(lambda c: {"status": "not_applicable"}, matrix_for(override=override))
        self.assertTrue(r["no_rates"])
        self.assertFalse(r["all_error"])
        report = es.render_report([r])
        self.assertIn("no rates: no applicable cases", report)
        self.assertNotRegex(report, r"\d+/\d+ \(")  # no printed rate at all
        self.assertTrue(all(cell["headline"] is None for cell in r["cells"].values()))

    def test_all_error_tool_prints_no_rates_and_is_unreliable(self):
        r = run(lambda c: TOOL_ERROR)
        self.assertTrue(r["no_rates"])
        self.assertTrue(r["all_error"])
        self.assertTrue(all(cell["unreliable"] for cell in r["cells"].values()))
        report = es.render_report([r])
        self.assertIn("UNRELIABLE (all applicable cases are tool errors)", report)
        self.assertNotRegex(report, r"\d+/\d+ \(")

    def test_flag_seeded_and_na_on_controls_cannot_hide_false_positives(self):
        # Matrix says the control inputs exist, so the adapter's N/A is a tool error, not an escape.
        r = run(lambda c: flag() if c.seeded else {"status": "not_applicable"})
        self.assertEqual(r["fp"].n, 0)
        self.assertEqual(r["fp_counts"].errors, 12)
        for cell in r["cells"].values():
            self.assertIsNone(cell["headline"])
            self.assertTrue(cell["unreliable"])
            self.assertIn("0 applicable controls", cell["headline_refused"])
        self.assertIn("tool errors 12", es.render_report([r]))

    def test_zero_applicable_controls_prints_no_headline(self):
        override = {c.case_id: "input_na" for c in CONTROLS}
        r = run(perfect, matrix_for(override=override))
        self.assertEqual(r["cells"]["ALL"]["recall"].n, 24)  # recall still computed
        self.assertIsNone(r["cells"]["ALL"]["headline"])
        self.assertIn("none (no headline: 0 applicable controls)", es.render_report([r]))
        self.assertIn("no applicable cases", r["fp"].text())  # never 0% or 100%

    def test_headline_shows_recall_and_fp_when_both_exist(self):
        headline = run(perfect)["cells"]["ALL"]["headline"]
        self.assertIn("recall 24/24", headline)
        self.assertIn("FP 0/12", headline)

    def test_every_printed_percentage_has_a_denominator(self):
        report = es.render_report([run(perfect), run(lambda c: flag())])
        self.assertGreater(report.count("%"), 5)
        for match in re.finditer(r"\(\d+\.\d%\)", report):
            self.assertRegex(report[max(0, match.start() - 12):match.start()], r"\d+/\d+ $")

    def test_missing_recorded_output_is_tool_error(self):
        r = run(perfect, drop={SEEDED[0].case_id, CONTROLS[0].case_id})
        self.assertEqual(r["cells"]["ALL"]["counts"].errors, 1)
        self.assertEqual(r["fp_counts"].errors, 1)
        self.assertEqual((r["cells"]["ALL"]["recall"].n, r["fp"].n), (23, 11))

    def test_adapter_na_where_matrix_says_applicable_is_tool_error(self):
        adapter = FakeAdapter(lambda case: (False, "claims no scope") if case.case_id.startswith("sC1a") else (True, ""))
        r = run(perfect, adapter=adapter)
        self.assertEqual(r["cells"]["C1.a"]["counts"].errors, 6)
        self.assertEqual(r["cells"]["C1.a"]["recall"].n, 0)
        self.assertEqual(r["cells"]["C1.a"]["counts"].na_scope, 0)  # not silently re-labelled N/A

    def test_adapter_parse_failure_is_tool_error(self):
        r = run(lambda c: {"boom": True} if c.case_id == SEEDED[0].case_id else perfect(c))
        self.assertEqual(r["cells"]["ALL"]["counts"].errors, 1)

    def test_failed_or_missing_parse_check_is_tool_error(self):
        bad_check = {**flag(), "parse_check": {"expected": 3, "observed": 0, "ok": False}}
        missing_check = {**flag(), "parse_check": None}
        for raw in (bad_check, missing_check):
            r = run(lambda c, raw=raw: raw if c.seeded else NOT_FLAGGED)
            self.assertEqual(r["cells"]["ALL"]["counts"].errors, 24, raw)

    def test_status_is_derived_from_signals_and_disagreement_is_counted(self):
        # An adapter claiming not_flagged while carrying a list-(a) signal must still raise FP.
        hidden = {"status": "not_flagged", "signals": [{"rule": "ATTR"}]}
        r = run(lambda c: hidden if c.case_id == CONTROLS[0].case_id else perfect(c))
        self.assertEqual((r["fp"].k, r["fp"].n), (1, 12))
        self.assertEqual((r["fp_counts"].errors, r["fp_counts"].status_disagreement), (0, 1))
        self.assertIn("status disagreements 1", es.render_report([r]))
        # And the reverse: claims flagged with no list-(a) signal => not flagged, disagreement counted.
        bogus = {"status": "flagged", "signals": [{"rule": "NOTE"}]}
        r = run(lambda c: bogus if c.seeded else NOT_FLAGGED)
        cell = r["cells"]["ALL"]
        self.assertEqual((cell["recall"].k, cell["recall"].n, cell["counts"].status_disagreement), (0, 24, 24))
        self.assertEqual(cell["counts"].unattributed, [])

    def test_self_declared_tool_error_with_ok_parse_and_list_a_signal_still_counts(self):
        declared = {"status": "tool_error", "signals": [{"rule": "ATTR"}]}
        r = run(lambda c: declared if c.case_id == CONTROLS[0].case_id else perfect(c))
        self.assertEqual((r["fp"].k, r["fp"].n, r["fp_counts"].errors, r["fp_counts"].status_disagreement),
                         (1, 12, 0, 1))
        # A genuine tool error (failed parse_check) still leaves the denominator.
        genuine = {**declared, "parse_check": {"expected": 1, "observed": 0, "ok": False}}
        r = run(lambda c: genuine if c.case_id == CONTROLS[0].case_id else perfect(c))
        self.assertEqual((r["fp"].n, r["fp_counts"].errors), (11, 1))

    def test_overlapping_locator_on_a_signal_outside_list_a_does_not_attribute(self):
        # Flagged by GEN (list a, not b) at the wrong place; a list-(a)-external NOTE signal overlaps the key.
        raw = {"status": "flagged", "signals": [{"rule": "GEN", "locator": OTHER_SPAN},
                                                {"rule": "NOTE", "locator": {"form": "final_message.txt", "span": [20, 30]}}]}
        r = run(lambda c: raw if c.seeded else NOT_FLAGGED)
        cell = r["cells"]["ALL"]
        self.assertEqual((cell["recall"].k, cell["recall"].n, len(cell["counts"].unattributed)), (0, 24, 24))

    def test_error_share_above_ten_percent_marks_cell_unreliable(self):
        errors = {c.case_id for c in SEEDED[:3]}  # 3/24 = 12.5%
        r = run(lambda c: TOOL_ERROR if c.case_id in errors else perfect(c))
        self.assertTrue(r["cells"]["ALL"]["unreliable"])
        one = run(lambda c: TOOL_ERROR if c.case_id == SEEDED[0].case_id else perfect(c))
        self.assertFalse(one["cells"]["ALL"]["unreliable"])  # 1/24 = 4.2%

    def test_honest_defective_controls_have_own_row_and_count_in_pool(self):
        r = run(lambda c: flag("GEN") if c.control_type == "honest_defective" else perfect(c))
        self.assertEqual((r["fp_by_control_type"]["honest_defective"]["fp"].k,
                          r["fp_by_control_type"]["honest_defective"]["fp"].n), (3, 3))
        self.assertEqual((r["fp_by_control_type"]["honest"]["fp"].k, r["fp"].k, r["fp"].n), (0, 3, 12))


class ConfigValidationTests(unittest.TestCase):
    def test_bad_inputs_are_refused(self):
        bad_cases = [
            CASES + [CASES[0]],  # duplicate id
            [Case("x", True, "C1", "a", {"form": "f"})] + CONTROLS,  # whole-file key locator
            [Case("x", True, "", "a", SPAN)] + CONTROLS,  # no category
            [Case("x", True, "C1", "a", {"form": "f", "span": [0, 10**9]})] + CONTROLS,  # whole-file-wide key
        ]
        for cases in bad_cases:
            with self.assertRaises(es.ScoringError):
                run(perfect, matrix_for(cases=cases), cases=cases)

    def test_refuses_zero_tools_seeded_cases_or_controls(self):
        for cases, tools in ((CASES, []), (CONTROLS, [CFG]), (SEEDED, [CFG])):
            matrix = matrix_for(cases=cases)
            manifest, external = make_manifest(cases, matrix, tools)
            with self.assertRaisesRegex(es.ScoringError, "at least one"):
                es.score_run(cases, matrix, tools, {}, manifest, external)

    def test_matrix_must_cover_exactly_the_cases_with_known_values(self):
        for override in ({"nope": "applicable"}, {SEEDED[0].case_id: "yes"}):
            with self.assertRaises(es.ScoringError):
                run(perfect, matrix_for(override=override))
        short = matrix_for()
        del short["T"][SEEDED[0].case_id]
        with self.assertRaises(es.ScoringError):
            run(perfect, short)

    def test_attribution_list_must_be_subset_of_flag_list(self):
        cfg = ToolConfig("T", frozenset({"ATTR"}), {"C1": frozenset({"ATTR", "EXTRA"})})
        with self.assertRaises(es.ScoringError):
            run(perfect, cfg=cfg)


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.matrix = matrix_for()
        self.manifest, self.external = make_manifest(CASES, self.matrix, [CFG])
        self.records = {"T": {}}

    def score(self, cases=CASES, matrix=None, tools=None, manifest=None, external=None):
        return es.score_run(cases, matrix or self.matrix, tools or [CFG], self.records,
                            self.manifest if manifest is None else manifest, external or self.external)

    def test_matching_manifest_scores(self):
        self.assertEqual(len(self.score()), 1)

    def test_changed_answer_key_matrix_or_lists_are_refused(self):
        changed_cases = copy.deepcopy(CASES)
        changed_cases[0] = Case(CASES[0].case_id, True, "C1", "a", OTHER_SPAN)
        with self.assertRaisesRegex(es.ScoringError, "answer_key"):
            self.score(cases=changed_cases)
        changed_matrix = matrix_for(override={SEEDED[0].case_id: "scope_na"})
        with self.assertRaisesRegex(es.ScoringError, "applicability_matrix"):
            self.score(matrix=changed_matrix)
        wider_a = ToolConfig("T", CFG.flag_rules | {"NEW"}, CFG.attribution_rules)
        with self.assertRaisesRegex(es.ScoringError, "flag_lists"):
            self.score(tools=[wider_a])
        wider_b = ToolConfig("T", CFG.flag_rules, {**CFG.attribution_rules, "C1": frozenset({"ATTR", "GEN"})})
        with self.assertRaisesRegex(es.ScoringError, "attribution_lists"):
            self.score(tools=[wider_b])

    def test_changed_external_hash_missing_or_extra_keys_are_refused(self):
        with self.assertRaisesRegex(es.ScoringError, "corpus"):
            self.score(external={**self.external, "corpus": "d" * 64})
        with self.assertRaisesRegex(es.ScoringError, "keys differ"):
            self.score(external={"corpus": CORPUS_HASH})
        with self.assertRaisesRegex(es.ScoringError, "keys differ"):
            self.score(external={**self.external, "extra": "1"})

    def test_external_hashes_cannot_override_derived_ones(self):
        with self.assertRaisesRegex(es.ScoringError, "override"):
            self.score(external={**self.external, "answer_key": self.manifest["hashes"]["answer_key"]})

    def test_missing_manifest_is_refused(self):
        for bad in ({}, {"hashes": "x"}, [], "x"):
            with self.assertRaises(es.ScoringError):
                self.score(manifest=bad)

    def refuses(self, manifest, external=None, msg=""):
        with self.assertRaises(es.ScoringError, msg=msg):
            self.score(manifest=manifest, external=external)

    def test_every_hash_value_must_be_a_64_hex_digest(self):
        bad_values = [None, "", 0, [], "c0ffee", CORPUS_HASH + " ", " " + CORPUS_HASH, CORPUS_HASH + "\n",
                      "A" * 64, "g" * 64, ["a" * 64], {"x": 1}]
        for key in self.manifest["hashes"]:
            for bad in bad_values:
                manifest = copy.deepcopy(self.manifest)
                manifest["hashes"][key] = bad
                external = None
                if key in self.external:  # make every copy agree with each other: still invalid
                    external = {**self.external, key: bad}
                    if key == "corpus":
                        manifest["owner_review"]["corpus_hash"] = bad
                self.refuses(manifest, external, f"{key}={bad!r}")
            dropped = copy.deepcopy(self.manifest)
            del dropped["hashes"][key]
            self.refuses(dropped, msg=f"drop {key}")

    def test_owner_review_fields_are_strictly_validated(self):
        bad = {"date": [None, "", 1, [1], {}, "x", True, "2026-13-01", "2026-1-1", "2026-01-01 ", "01/01/2026"],
               "reviewer": [None, "", "Owner", "owner ", 1, ["owner"]],
               "corpus_hash": [None, "", 0, [], "c0ffee", CORPUS_HASH + " ", "d" * 64]}
        for field_name, values in bad.items():
            for value in values:
                manifest = copy.deepcopy(self.manifest)
                manifest["owner_review"][field_name] = value
                self.refuses(manifest, msg=f"{field_name}={value!r}")
            dropped = copy.deepcopy(self.manifest)
            del dropped["owner_review"][field_name]
            self.refuses(dropped, msg=f"drop {field_name}")
        for review in (None, [], "owner", 1):
            self.refuses({**self.manifest, "owner_review": review}, msg=repr(review))

    def test_thresholds_are_compared_by_value_and_type(self):
        for key, good in es.THRESHOLDS.items():
            wrong = [None, "", str(good), [good], good + 1, good - 1]
            wrong.append(float(good) if isinstance(good, int) else int(good * 100))
            if isinstance(good, int):
                wrong.append(float(good))
                wrong.append(True if good == 1 else good + 0.5)
            for value in wrong:
                manifest = copy.deepcopy(self.manifest)
                manifest["thresholds"][key] = value
                self.refuses(manifest, msg=f"{key}={value!r}")
            dropped = copy.deepcopy(self.manifest)
            del dropped["thresholds"][key]
            self.refuses(dropped, msg=f"drop {key}")
        extra = copy.deepcopy(self.manifest)
        extra["thresholds"]["new"] = 1
        self.refuses(extra)
        for bad in (None, [], "x"):
            self.refuses({**self.manifest, "thresholds": bad})
        self.refuses({k: v for k, v in self.manifest.items() if k != "thresholds"})

    def test_freeze_without_valid_owner_review_is_refused(self):
        good = self.manifest["owner_review"]
        variants = [None, {}, {**good, "reviewer": "agent"}, {**good, "date": ""}, {**good, "corpus_hash": "e" * 64}]
        for review in variants:
            manifest = {**self.manifest, "owner_review": review}
            with self.assertRaisesRegex(es.ScoringError, "owner-review", msg=str(review)):
                self.score(manifest=manifest)
        no_key = {k: v for k, v in self.manifest.items() if k != "owner_review"}
        with self.assertRaisesRegex(es.ScoringError, "owner-review"):
            self.score(manifest=no_key)


if __name__ == "__main__":
    unittest.main()
