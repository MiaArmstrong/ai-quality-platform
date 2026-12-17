"""Schema-shape and rule-boundary tests for the claim ledger (issue #14, PR 2).

The per-rule failing fixtures live in tests/fixtures/qa_team_reports/ and are exercised by
tests/test_check_qa_team_report.py. These tests cover the schema's required-when conditions
and the edges of individual rules. A checker PASS proves consistency only: it cannot detect an
omitted claim or an invented evidence record.
"""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from tools import check_qa_team_report as checker

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/qa_team_reports"
COMPLETE = ROOT / "tests/fixtures/qa_team_report_ledger.complete.example.v1.json"


def load():
    return json.loads(COMPLETE.read_text(encoding="utf-8"))


class SchemaShapeTests(unittest.TestCase):
    def ids(self, fn):
        doc = load()
        fn(doc)
        return checker.check_ledger(doc).rule_ids

    def test_base_example_is_clean(self):
        self.assertEqual([], self.ids(lambda d: None))

    def test_reproduced_without_evidence_is_schema_invalid(self):
        self.assertEqual(["schema-invalid"], self.ids(lambda d: d["validation_claims"][0].pop("evidence")))

    def test_blocked_needs_reason_and_prerequisite(self):
        def blocked(d):
            c = d["validation_claims"][0]
            c.update(disposition="BLOCKED", reason="x")
            c.pop("evidence")
        self.assertEqual(["schema-invalid"], self.ids(blocked))  # no missing_prerequisite

    def test_excluded_needs_reason(self):
        def excluded(d):
            c = d["validation_claims"][0]
            c.update(disposition="EXCLUDED")
            c.pop("evidence")
        self.assertEqual(["schema-invalid"], self.ids(excluded))

    def test_independent_run_needs_who_where_and_what(self):
        for key in ("execution_kind", "executed_by_agent_id", "ran_in", "observed_result", "record_ref"):
            with self.subTest(key):
                self.assertEqual({"schema-invalid"}, set(self.ids(lambda d: d["validation_claims"][0]["evidence"].pop(key))))

    def test_registered_tool_evidence_needs_every_mapped_field(self):
        for key in ("tool_versions", "exit_status", "defect_count", "unsupported_count", "record_sha256", "check_config", "population"):
            with self.subTest(key):
                self.assertIn("claim-evidence-record-incomplete", self.ids(lambda d: d["validation_claims"][0]["evidence"].pop(key)))

    def test_evidence_revisions_must_be_full_commit_ids(self):
        self.assertEqual(["schema-invalid"], self.ids(lambda d: d["validation_claims"][0]["evidence"]["ran_in"].update(head_revision="2222222")))
        self.assertEqual(["schema-invalid"], self.ids(lambda d: d["validation_claims"][0]["verifier_assessment"].update(revision_checked="2222222")))

    def test_exact_or_equivalent_method_needs_procedure_and_provenance(self):
        self.assertEqual(["schema-invalid"], self.ids(lambda d: d["validation_claims"][0]["reproduction"].pop("procedure")))
        self.assertEqual(["schema-invalid"], self.ids(lambda d: d["validation_claims"][0]["reproduction"].pop("command_provenance")))

    def test_extraction_status_conditions(self):
        self.assertEqual(["schema-invalid"], self.ids(lambda d: d["claims_extraction"].pop("sources_examined")))
        self.assertEqual(["schema-invalid"], self.ids(lambda d: d.update(claims_extraction={"status": "not_assessed"})))

    def test_claim_id_must_be_a_single_token(self):
        for bad in ("C 1", "", "C1,C2", "-C1", "a", "claim", "x_y"):  # no space, comma or leading dash; at least one digit
            with self.subTest(bad):
                self.assertEqual(["schema-invalid"], self.ids(lambda d: d["validation_claims"][0].update(id=bad)))

    def test_material_field_is_gone_and_unknown_fields_are_rejected(self):
        self.assertEqual(["schema-invalid"], self.ids(lambda d: d["validation_claims"][0].update(material=True)))
        self.assertEqual(["schema-invalid"], self.ids(lambda d: d["validation_claims"][0]["reproduction"].update(capability_needs=["x"])))

    def test_old_ledgers_without_claims_still_validate_when_incomplete(self):
        doc = json.loads((ROOT / "tests/fixtures/qa_team_report_ledger.example.v1.json").read_text(encoding="utf-8"))
        self.assertEqual([], checker.check_ledger(doc).rule_ids)


class RuleEdgeTests(unittest.TestCase):
    def ids(self, fn):
        doc = load()
        fn(doc)
        return checker.check_ledger(doc).rule_ids

    @staticmethod
    def gap(d, claim_id="C1", decisions=()):
        c = d["validation_claims"][0]
        c.update(id=claim_id, disposition="UNKNOWN", reason="not run")
        c.pop("evidence"); c.pop("verifier_assessment")
        d["outstanding_human_decisions"] = list(decisions)

    def test_gap_id_matches_whole_tokens_only(self):
        for text in ("C1", "c1: needs a human", "see (C1).", "C1, C2", "decision about C1"):
            with self.subTest(text):
                self.assertEqual([], self.ids(lambda d: self.gap(d, decisions=[text])))
        for text in ("C10 is open", "XC1", "C1-2 is open", "C1_x", "unrelated"):
            with self.subTest(text):
                self.assertEqual(["claim-gap-not-listed"], self.ids(lambda d: self.gap(d, decisions=[text])))

    def test_incomplete_reports_need_no_gap_listing_and_no_extraction(self):
        def incomplete(d):
            self.gap(d)
            d["completion_claimed"] = False
            d.pop("claims_extraction"); d.pop("validation_claims")
        self.assertEqual([], self.ids(incomplete))

    def test_claims_without_extraction_are_inconsistent(self):
        self.assertEqual(["claim-extraction-missing", "claim-extraction-inconsistent"], sorted(self.ids(lambda d: d.pop("claims_extraction")), reverse=True))

    def test_independent_claim_counts_as_a_target_check_for_the_warning(self):
        doc = load(); doc["checks"] = []
        self.assertEqual([], checker.check_ledger(doc).warning_ids)
        doc["validation_claims"][0]["disposition"] = "UNKNOWN"; doc["validation_claims"][0]["reason"] = "x"
        doc["validation_claims"][0].pop("verifier_assessment")
        doc["outstanding_human_decisions"] = ["C1"]
        self.assertEqual(["completion-without-checks"], checker.check_ledger(doc).warning_ids)

    def test_count_special_keys_compare_total_and_validated(self):
        def claim(d, category, count):
            d["validation_claims"][0]["claimed_population"] = {"category": category, "unit": "added_line", "count": count}
        self.assertEqual([], self.ids(lambda d: claim(d, "validated", 44)))
        self.assertEqual([], self.ids(lambda d: claim(d, "total_found", 44)))
        self.assertEqual(["claim-count-mismatch"], self.ids(lambda d: claim(d, "total_found", 45)))
        self.assertEqual(["claim-count-mismatch"], self.ids(lambda d: claim(d, "file", 44)))  # different category: 2 files, not 44

    def test_narrowed_scope_and_overrides_count_as_limits(self):
        for cfg in ({"scope": "paths"}, {"scope": "all_markdown_at_head", "unmatched_paths": ["docs/*.md"]}, {"attribute_overrides": [{"file": ".gitattributes"}]}):
            with self.subTest(cfg):
                def narrow(d):
                    d["validation_claims"][0]["evidence"]["check_config"].update(cfg)
                    d["validation_claims"][0]["reproduction"].pop("differences")
                    d["validation_claims"][0]["verifier_assessment"]["verdict"] = "SUPPORTED_WITH_CONCERNS"
                self.assertEqual(["claim-equivalent-scope-undisclosed", "claim-limits-undisclosed"], sorted(self.ids(narrow)))

    def test_author_script_never_backs_failed_either(self):
        def fn(d):
            c = d["validation_claims"][0]
            c["disposition"] = "FAILED"
            c["evidence"].update(exit_status=1, defect_count=1)
            c["reproduction"]["command_provenance"] = "pr_supplied_script"
            d["stages"]["triage"] = {"disposition": "RAN", "role": "failure_triage_analyst", "model": "m", "agent_id": "agent-t", "execution_kind": "native_delegation"}
        self.assertEqual(["claim-author-script-executed"], self.ids(fn))

    def test_stale_evidence_rule_fires_for_every_non_unknown_disposition(self):
        stale = {"ran_in": {"repository": "example-org/example-service", "base_revision": None, "head_revision": None}, "record_ref": "x"}
        for disp in ("REPRODUCED", "EXCLUDED"):
            with self.subTest(disp):
                def fn(d):
                    c = d["validation_claims"][0]
                    c["stale_evidence"] = stale
                    if disp == "EXCLUDED":
                        c.update(disposition="EXCLUDED", reason="x"); c.pop("evidence"); c.pop("verifier_assessment")
                        d["outstanding_human_decisions"] = ["C1"]
                self.assertEqual(["claim-stale-evidence-not-unknown"], self.ids(fn))

    def test_single_agent_review_may_carry_claims_but_no_team_fields(self):
        doc = json.loads((FIXTURES / "pass/single-agent-claims.md").read_text(encoding="utf-8").split("```json\n")[1].split("\n```")[0])
        self.assertEqual([], checker.check_ledger(doc).rule_ids)
        doc["completion_claimed"] = True
        self.assertEqual(["single-agent-completion-claim"], checker.check_ledger(doc).rule_ids)


class FenceAndMigrationTests(unittest.TestCase):
    def test_evidence_in_a_text_fence_passes_and_in_a_json_fence_is_rejected(self):
        self.assertEqual("PASS", checker.check_file(FIXTURES / "pass/evidence-in-text-fence.md").verdict)
        self.assertEqual(["ledger-block-multiple"], checker.check_file(FIXTURES / "fail/ledger-block-multiple--evidence-json-fence.md").rule_ids)

    def test_every_team_completion_fixture_declares_claims_extraction(self):
        """Migration guard (issue #14): a completed team_qa fixture without claims_extraction would now be rejected."""
        seen = 0
        for path in sorted(FIXTURES.glob("*/*")):
            if path.name.startswith("claim-extraction-missing"):
                continue  # the failing fixtures for that very rule
            text = path.read_text(encoding="utf-8")
            body = text if path.suffix == ".json" else (text.split("```json\n")[1].split("\n```")[0] if text.count("```json\n") == 1 else "")
            try:
                doc = json.loads(body)
            except ValueError:
                continue
            if isinstance(doc, dict) and doc.get("report_kind") == "team_qa" and doc.get("completion_claimed") is True:
                seen += 1
                self.assertIn("claims_extraction", doc, path.name)
        self.assertGreaterEqual(seen, 20)

    def test_complete_fixtures_carry_a_real_looking_reproduced_claim(self):
        for name in ("complete-approved", "complete-rejected"):
            doc = json.loads((FIXTURES / f"pass/{name}.md").read_text(encoding="utf-8").split("```json\n")[1].split("\n```")[0])
            self.assertEqual("REPRODUCED", doc["validation_claims"][0]["disposition"])
            self.assertEqual("independent_run", doc["validation_claims"][0]["evidence"]["source"])


if __name__ == "__main__":
    unittest.main()
