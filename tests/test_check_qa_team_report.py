"""Tests for the offline QA Agent Team report checker (issue #58).

Synthetic fixtures prove the checker's rules. They do not prove host behavior,
and a checker PASS does not prove any stage ran.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools import check_qa_team_report as checker

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/qa_team_reports"
PASS_DIR = FIXTURES / "pass"
FAIL_DIR = FIXTURES / "fail"
EXAMPLE_INCOMPLETE = ROOT / "tests/fixtures/qa_team_report_ledger.example.v1.json"
EXAMPLE_COMPLETE = ROOT / "tests/fixtures/qa_team_report_ledger.complete.example.v1.json"

# Every violation rule id the checker defines. Hardcoded so that dropping a rule
# or its fixture fails a test.
ALL_RULE_IDS = {
    "ledger-block-missing", "ledger-block-multiple", "ledger-block-unterminated",
    "ledger-json-invalid", "ledger-duplicate-key", "schema-invalid",
    "completion-stage-not-run", "completion-triage-blocked", "completion-signoff-not-human",
    "completion-closeout-mismatch", "completion-nontarget-execute",
    "completion-mock-stage", "completion-failure-without-triage",
    "verifier-not-run", "verifier-same-agent", "verifier-claim-contradicts-agents",
    "check-nontarget-kind-executed", "target-executed-without-ran-in", "target-mismatch",
    "skipped-stage-has-agent-fields", "ran-stage-has-reason",
    "single-agent-has-team-fields", "single-agent-completion-claim",
    "prose-completion-disagrees",
    # claim ledger (issue #14)
    "claim-id-duplicate", "claim-reproduced-author-only", "claim-evidence-nontarget-kind",
    "claim-evidence-agent-mismatch", "claim-evidence-repo-mismatch", "claim-evidence-base-mismatch",
    "claim-evidence-stale-head", "claim-stale-evidence-not-unknown", "claim-reproduced-exit-nonzero",
    "claim-reproduced-empty-population", "claim-reproduced-has-defects",
    "claim-failed-evidence-inconsistent", "claim-failed-without-triage",
    "claim-exit-disposition-mismatch", "claim-count-mismatch", "claim-reproduced-not-attempted", "claim-failure-relabelled", "claim-failed-refuted-not-listed",
    "claim-evidence-wrong-check", "claim-evidence-tool-unrecognized", "claim-evidence-record-incomplete",
    "claim-unsupported-count-contradiction",
    "claim-equivalent-scope-undisclosed", "claim-limits-undisclosed", "claim-limits-plain-supported",
    "claim-author-script-executed", "claim-extraction-missing", "claim-extraction-inconsistent",
    "claim-verifier-assessment-missing", "claim-verifier-agent-mismatch", "claim-verifier-not-distinct",
    "claim-verifier-revision-mismatch", "claim-reproduced-refuted-completion", "claim-gap-not-listed",
}
ALL_WARNING_IDS = {
    "base-equals-head", "completion-without-checks", "ledger-not-at-end",
    "claims-none-found", "claim-count-differs-noted", "claim-count-not-recorded", "claim-reproduced-refuted-open",
}


def expected_ids(path: Path) -> set[str]:
    """Fixture name: <id>[+<id>...][--variant].md"""
    return set(path.stem.split("--")[0].split("+"))


def run_cli(*args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = checker.main(list(args))
    return code, out.getvalue(), err.getvalue()


class FixtureTests(unittest.TestCase):
    def test_fixture_lists_are_non_empty(self):
        self.assertTrue(list(PASS_DIR.glob("*")))
        self.assertTrue(list(FAIL_DIR.glob("*.md")))

    def test_required_passing_fixtures_exist(self):
        names = {p.stem for p in PASS_DIR.glob("*")}
        for required in ("complete-approved", "complete-rejected", "incomplete-honest",
                         "single-agent-review", "docs-only", "workspace-mismatch-honest", "bare-ledger"):
            self.assertIn(required, names)

    def test_passing_fixtures_pass(self):
        for path in sorted(PASS_DIR.glob("*")):
            with self.subTest(path.name):
                result = checker.check_file(path)
                self.assertEqual([], result.violations)
                self.assertEqual("PASS", result.verdict)

    def test_failing_fixtures_reject_with_only_expected_ids(self):
        paths = sorted(FAIL_DIR.glob("*.md"))
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(path.name):
                result = checker.check_file(path)
                self.assertEqual("REJECT", result.verdict)
                self.assertEqual(expected_ids(path), set(result.rule_ids))

    def test_every_rule_has_a_failing_fixture(self):
        covered = set().union(*(expected_ids(p) for p in FAIL_DIR.glob("*.md")))
        self.assertEqual(ALL_RULE_IDS, covered)

    def test_57_examples_pass(self):
        for path in (EXAMPLE_INCOMPLETE, EXAMPLE_COMPLETE):
            with self.subTest(path.name):
                self.assertEqual([], checker.check_file(path).violations)


class WarningTests(unittest.TestCase):
    def test_warnings_are_separate_from_violations(self):
        seen = set()
        for path in sorted(PASS_DIR.glob("*.md")):
            result = checker.check_file(path)
            self.assertEqual("PASS", result.verdict, path.name)
            seen.update(result.warning_ids)
        self.assertEqual(ALL_WARNING_IDS, seen)

    def test_each_warning_comes_from_its_fixture(self):
        for name, wids in (("base-equals-head", ["base-equals-head"]),
                           ("docs-only", ["claims-none-found", "completion-without-checks"]),
                           ("completion-no-target-checks", ["claims-none-found", "completion-without-checks"]),
                           ("ledger-not-at-end", ["ledger-not-at-end"]),
                           ("claim-count-differs-noted", ["claim-count-differs-noted"]),
                           ("claim-category-missing-noted", ["claim-count-differs-noted"]),
                           ("claim-count-not-recorded", ["claim-count-not-recorded"]),
                           ("claim-reproduced-refuted-open", ["claim-reproduced-refuted-open"])):
            with self.subTest(name):
                self.assertEqual(wids, sorted(checker.check_file(PASS_DIR / f"{name}.md").warning_ids))

    def test_clean_reports_have_no_warnings(self):
        for name in ("complete-approved", "complete-rejected", "incomplete-honest", "single-agent-review"):
            with self.subTest(name):
                self.assertEqual([], checker.check_file(PASS_DIR / f"{name}.md").warnings)

    def test_abbreviated_base_equal_to_full_head_warns(self):
        ledger = json.loads(EXAMPLE_INCOMPLETE.read_text(encoding="utf-8"))
        ledger["target"]["base_revision"] = "2222222bbbbbbb"
        ledger["target"]["head_revision"] = "2222222bbbbbbb0000"
        self.assertEqual(["base-equals-head"], checker.check_ledger(ledger).warning_ids)


class ExtractionTests(unittest.TestCase):
    def test_other_language_fences_are_not_ledgers(self):
        text = (PASS_DIR / "incomplete-honest.md").read_text(encoding="utf-8")
        text = "```bash\necho hi\n```\n\n" + text
        self.assertEqual("PASS", checker.check_text(text).verdict)

    def test_bare_json_text(self):
        self.assertEqual("PASS", checker.check_text(EXAMPLE_COMPLETE.read_text(encoding="utf-8"), bare_json=True).verdict)
        self.assertEqual(["ledger-json-invalid"], checker.check_text("{", bare_json=True).rule_ids)

    def test_empty_report_has_no_ledger(self):
        self.assertEqual(["ledger-block-missing"], checker.check_text("").rule_ids)

    def test_non_object_json_is_schema_invalid(self):
        self.assertEqual(["schema-invalid"], checker.check_text("[]", bare_json=True).rule_ids)

    def test_cross_field_rules_do_not_run_on_schema_invalid_ledger(self):
        ledger = json.loads(EXAMPLE_COMPLETE.read_text(encoding="utf-8"))
        del ledger["claims_label"]
        ledger["stages"]["verify"]["agent_id"] = "agent-b"  # would also be verifier-same-agent
        self.assertEqual({"schema-invalid"}, set(checker.check_ledger(ledger).rule_ids))


class RobustnessTests(unittest.TestCase):
    def test_utf8_bom_is_accepted_for_markdown_and_bare_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            for src in (PASS_DIR / "complete-approved.md", PASS_DIR / "bare-ledger.json"):
                with self.subTest(src.name):
                    path = Path(tmp) / src.name
                    path.write_bytes(b"\xef\xbb\xbf" + src.read_bytes())
                    self.assertEqual("PASS", checker.check_file(path).verdict)
                    self.assertEqual(0, run_cli(str(path))[0])

    def test_utf8_bom_before_a_fence_first_report(self):
        body = (PASS_DIR / "bare-ledger.json").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fence-first.md"
            path.write_bytes(b"\xef\xbb\xbf" + f"```json\n{body}\n```\n".encode("utf-8"))
            self.assertEqual("PASS", checker.check_file(path).verdict)

    def test_deeply_nested_json_is_a_classified_rejection_not_a_traceback(self):
        deep = "[" * 100000 + "]" * 100000
        self.assertEqual(["ledger-json-invalid"], checker.check_text(deep, bare_json=True).rule_ids)
        self.assertEqual(["ledger-json-invalid"], checker.check_text(f"```json\n{deep}\n```\n").rule_ids)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deep.json"
            path.write_text(deep, encoding="utf-8")
            code, out, _ = run_cli(str(path), "--json")
        self.assertEqual(1, code)
        self.assertEqual(["ledger-json-invalid"], [v["rule_id"] for v in json.loads(out)["violations"]])

    def test_deeply_nested_non_ledger_fence_does_not_crash(self):
        deep = "[" * 100000 + "]" * 100000
        text = (PASS_DIR / "incomplete-honest.md").read_text(encoding="utf-8") + f"\n```text\n{deep}\n```\n"
        self.assertEqual("PASS", checker.check_text(text).verdict)

    def test_duplicate_key_in_bare_json(self):
        text = '{"schema_version": "x", "schema_version": "y"}'
        self.assertEqual(["ledger-duplicate-key"], checker.check_text(text, bare_json=True).rule_ids)

    def test_non_ledger_fence_with_json_content_is_not_a_second_ledger(self):
        text = (PASS_DIR / "incomplete-honest.md").read_text(encoding="utf-8") + '\n```yaml\n{"a": 1}\n```\n'
        self.assertEqual([], checker.check_text(text).rule_ids)


class GenericityTests(unittest.TestCase):
    """No rule may branch on repository names."""

    @staticmethod
    def _rename(text: str) -> str:
        return text.replace("example-org/example-service", "acme/zeta-widget")

    def test_renaming_the_repository_changes_no_verdict(self):
        paths = sorted(PASS_DIR.glob("*.md")) + sorted(FAIL_DIR.glob("*.md"))
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(path.name):
                original = checker.check_file(path)
                renamed = checker.check_text(self._rename(path.read_text(encoding="utf-8")))
                self.assertEqual(original.rule_ids, renamed.rule_ids)
                self.assertEqual(original.warning_ids, renamed.warning_ids)

    def test_source_does_not_mention_repository_names(self):
        source = Path(checker.__file__).read_text(encoding="utf-8")
        for name in ("ai-quality-platform", "example-org", "example-service"):
            self.assertNotIn(name, source)


class RuleBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.complete = json.loads(EXAMPLE_COMPLETE.read_text(encoding="utf-8"))

    def ids(self, fn):
        doc = copy.deepcopy(self.complete)
        fn(doc)
        return checker.check_ledger(doc).rule_ids

    @staticmethod
    def drop_claims(doc):
        """These stage tests are about stages, not claim evidence (which is bound to the stage agents)."""
        doc.pop("validation_claims")
        doc["claims_extraction"] = {"status": "none_found", "sources_examined": ["synthetic PR description"], "extracted_by_stage": "intake"}

    @staticmethod
    def set_verifier(doc, agent_id):
        """Change the verify stage's agent and keep the claim assessment bound to it (claim-verifier-agent-mismatch)."""
        doc["stages"]["verify"]["agent_id"] = agent_id
        doc["validation_claims"][0]["verifier_assessment"]["agent_id"] = agent_id

    def test_rejected_signoff_with_skipped_closeout_is_complete(self):
        def fn(d):
            d["stages"]["qa_signoff"]["signoff_outcome"] = "rejected"
            d["stages"]["knowledge_closeout"] = {"disposition": "SKIPPED", "reason": "sign-off rejected"}
        self.assertEqual([], self.ids(fn))

    def test_provider_reasoning_only_check_is_fine_when_not_claimed_as_target(self):
        def fn(d):
            d["checks"][0]["execution_kind"] = "provider_reasoning_only"
            d["checks"][0]["target_executed"] = False
        self.assertEqual([], self.ids(fn))

    def test_abbreviated_ran_in_revision_matches_full_head(self):
        def fn(d):
            d["target"]["head_revision"] = "2222222bbbbbbb0000"
        self.assertEqual([], self.ids(fn))

    def test_incomplete_report_may_have_blocked_required_stage(self):
        def fn(d):
            self.drop_claims(d)
            d["completion_claimed"] = False
            d["stages"]["execute"] = {"disposition": "BLOCKED", "reason": "no sandbox"}
            d["distinct_verifier_claimed"] = False
        self.assertEqual([], self.ids(fn))

    def test_distinct_verifier_claim_without_executor_run_rejected(self):
        def fn(d):
            self.drop_claims(d)
            d["completion_claimed"] = False
            d["stages"]["execute"] = {"disposition": "BLOCKED", "reason": "no sandbox"}
        self.assertEqual(["verifier-not-run"], self.ids(fn))

    def test_deleting_the_verify_stage_is_rejected(self):
        self.assertEqual(["schema-invalid"], self.ids(lambda d: d["stages"].pop("verify")))

    def test_replacing_human_signoff_with_agent_signoff_is_rejected(self):
        agent = {"disposition": "RAN", "role": "qa_signoff", "model": "m", "agent_id": "agent-e", "execution_kind": "native_delegation"}
        self.assertEqual(["completion-signoff-not-human"], self.ids(lambda d: d["stages"].update(qa_signoff=agent)))

    def test_agent_ids_compare_after_strip_and_casefold(self):
        # the claim assessment follows the verify stage, so the claim is also assessed by its own executor
        self.assertEqual({"verifier-same-agent", "claim-verifier-not-distinct"}, set(self.ids(lambda d: self.set_verifier(d, "\tAgent-B "))))

    def test_check_with_no_result_creates_no_triage_requirement(self):
        def fn(d):
            d["checks"][0].pop("result", None)
            d["stages"]["triage"] = {"disposition": "SKIPPED", "reason": "no result recorded"}
        self.assertEqual([], self.ids(fn))

    def test_failing_check_with_triage_run_is_accepted(self):
        def fn(d):
            d["checks"][0]["result"] = "fail"
            d["stages"]["triage"] = {"disposition": "RAN", "role": "failure_triage_analyst", "model": "m", "agent_id": "agent-t", "execution_kind": "native_delegation"}
        self.assertEqual([], self.ids(fn))

    def test_provider_reasoning_only_verifier_is_allowed(self):
        self.assertEqual([], self.ids(lambda d: d["stages"]["verify"].update(execution_kind="provider_reasoning_only")))

    def test_mock_verifier_without_any_claim_is_not_rejected(self):
        def fn(d):
            self.drop_claims(d)
            d["completion_claimed"] = False
            d["distinct_verifier_claimed"] = False
            d["stages"]["verify"]["agent_id"] = d["stages"]["execute"]["agent_id"]
            d["stages"]["verify"]["execution_kind"] = "mock"
        self.assertEqual([], self.ids(fn))

    def test_all_violations_are_listed_not_just_first(self):
        def fn(d):
            d["stages"]["intake"] = {"disposition": "BLOCKED", "reason": "x"}
            self.set_verifier(d, "agent-b")
            d["checks"][0].pop("ran_in")
        self.assertEqual(
            {"completion-stage-not-run", "verifier-same-agent", "target-executed-without-ran-in",
             "claim-verifier-not-distinct"},
            set(self.ids(fn)),
        )


class CliTests(unittest.TestCase):
    def test_pass_exits_zero_and_states_what_pass_means(self):
        code, out, _ = run_cli(str(PASS_DIR / "complete-approved.md"))
        self.assertEqual(0, code)
        self.assertTrue(out.startswith("PASS"))
        self.assertIn("does not prove any stage ran", out)

    def test_reject_exits_one_and_lists_rule_ids(self):
        code, out, _ = run_cli(str(FAIL_DIR / "verifier-same-agent.md"))
        self.assertEqual(1, code)
        self.assertTrue(out.startswith("REJECT"))
        self.assertIn("[verifier-same-agent]", out)

    def test_json_output(self):
        code, out, _ = run_cli(str(FAIL_DIR / "target-mismatch.md"), "--json")
        self.assertEqual(1, code)
        payload = json.loads(out)
        self.assertEqual("REJECT", payload["verdict"])
        self.assertEqual(["target-mismatch"], [v["rule_id"] for v in payload["violations"]])
        code, out, _ = run_cli(str(PASS_DIR / "docs-only.md"), "--json")
        self.assertEqual(0, code)
        self.assertEqual(
            ["claims-none-found", "completion-without-checks"], sorted(w["rule_id"] for w in json.loads(out)["warnings"])
        )

    def test_warnings_do_not_change_exit_code(self):
        self.assertEqual(0, run_cli(str(PASS_DIR / "base-equals-head.md"))[0])

    def test_unreadable_file_exits_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _, err = run_cli(str(Path(tmp) / "missing.md"))
        self.assertEqual(2, code)
        self.assertIn("cannot read", err)

    def test_script_entry_point_exit_code(self):
        script = ROOT / "tools/check_qa_team_report.py"
        ok = subprocess.run([sys.executable, str(script), str(PASS_DIR / "complete-approved.md")], capture_output=True, text=True, cwd=ROOT)
        bad = subprocess.run([sys.executable, str(script), str(FAIL_DIR / "ledger-block-missing.md")], capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(0, ok.returncode, ok.stderr)
        self.assertEqual(1, bad.returncode, bad.stderr)


if __name__ == "__main__":
    unittest.main()
