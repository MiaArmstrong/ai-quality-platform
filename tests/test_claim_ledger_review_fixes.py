"""Tests added after the independent review of the claim ledger (issue #14, PR 2, fix round).

Each test fails if the fix it names is removed. Variants are built in code from one base report
(the complete example) instead of adding report files; the per-rule failing fixtures stay in
tests/fixtures/qa_team_reports/.
"""

from __future__ import annotations

import copy
import json
import re
import unittest
from pathlib import Path

from tests.claim_ledger_support import (
    COMPLETE_EXAMPLE, claim_from_record, run_tool_subprocess, team_ledger,
)
from tests.claims_support import pr_repo
from tools import check_qa_team_report as checker

ROOT = Path(__file__).resolve().parents[1]
TRIAGE = {"disposition": "RAN", "role": "failure_triage_analyst", "model": "m", "agent_id": "agent-t", "execution_kind": "native_delegation"}


def base():
    return json.loads(COMPLETE_EXAMPLE.read_text(encoding="utf-8"))


def claim(d, i=0):
    return d["validation_claims"][i]


def ids(fn, completion=True):
    d = base()
    fn(d)
    if not completion:
        d["completion_claimed"] = False
    return checker.check_ledger(d).rule_ids


def gap(d, disp="UNKNOWN", listed=True, keep_evidence=False):
    c = claim(d)
    c.update(disposition=disp, reason="not run")
    if disp == "BLOCKED":
        c["missing_prerequisite"] = "shallow clone"
    c.pop("verifier_assessment")
    if not keep_evidence:
        c.pop("evidence")
    d["outstanding_human_decisions"] = ["C1: not run"] if listed else []


def failed(d):
    d["stages"]["triage"] = TRIAGE
    c = claim(d)
    c["disposition"] = "FAILED"
    c["evidence"].update(exit_status=1, defect_count=2)


class Repo(unittest.TestCase):
    def repo(self, base_files, pr_files):
        repo, b, h = pr_repo(base_files, pr_files)
        self.addCleanup(repo.close)
        return repo, b, h

    def check(self, b, h, claims, **kw):
        return checker.check_ledger(team_ledger(b, h, claims, **kw))


class B1B2B3(unittest.TestCase):
    def test_b1_not_attempted_cannot_back_reproduced_or_failed(self):
        self.assertEqual(["claim-reproduced-not-attempted"], ids(lambda d: claim(d).update(reproduction={"method": "not_attempted"})))
        def f(d):
            failed(d)
            claim(d)["reproduction"] = {"method": "not_attempted"}
        self.assertEqual(["claim-reproduced-not-attempted"], ids(f))

    def test_b2_a_failure_at_the_current_head_cannot_be_relabelled(self):
        for disp in ("EXCLUDED", "UNKNOWN", "BLOCKED"):
            with self.subTest(disp):
                def fn(d):
                    gap(d, disp, keep_evidence=True)
                    claim(d)["evidence"].update(exit_status=1, defect_count=3)
                self.assertEqual(["claim-failure-relabelled"], ids(fn))

    def test_b2_an_old_head_run_belongs_in_stale_evidence(self):
        other = "3" * 40
        def in_evidence(d):
            gap(d, keep_evidence=True)
            claim(d)["evidence"]["ran_in"]["head_revision"] = other
        self.assertEqual(["claim-evidence-stale-head"], ids(in_evidence))  # R5: an old-head run left in evidence under UNKNOWN
        def stale(d):
            gap(d, keep_evidence=True)
            c = claim(d)
            c["stale_evidence"] = {"ran_in": c.pop("evidence")["ran_in"], "record_ref": "handoff artifact"}
            c["stale_evidence"]["ran_in"]["head_revision"] = other
        self.assertEqual([], ids(stale))

    def test_b3_evidence_from_the_wrong_check_does_not_back_a_claim(self):
        for kind in ("markdown_links", "markdown_tables", "other"):
            with self.subTest(kind):
                self.assertEqual(["claim-evidence-wrong-check"], ids(lambda d: claim(d)["scope"].update(kind=kind)))


class B4B5Limits(Repo):
    def test_b4_a_count_of_unfetched_external_links_is_a_limit(self):
        ext = "# G\n\n[a](page.md)\n" + "".join(f"[e{i}](https://example.invalid/{i})\n" for i in range(41))
        repo, b, h = self.repo({"README.md": "# D\n", "page.md": "# P\n"}, {"guide.md": ext})
        _, rec = run_tool_subprocess(repo, "md-links", b, h)
        self.assertEqual(41, rec["population"]["by_category"]["external_not_fetched"])
        cl = claim_from_record("C1", rec, "REPRODUCED", kind="markdown_links", claimed={"category": "external_not_fetched", "unit": "link", "count": 41},
                               text="all 41 external links work")
        self.assertEqual({"claim-limits-undisclosed", "claim-limits-plain-supported"}, set(self.check(b, h, [cl]).rule_ids))
        ok = claim_from_record("C1", rec, "REPRODUCED", kind="markdown_links", claimed={"category": "external_not_fetched", "unit": "link", "count": 41},
                               text="all 41 external links work", verdict="SUPPORTED_WITH_CONCERNS", limits=["items_not_validated"])
        self.assertEqual([], self.check(b, h, [ok]).rule_ids)

    def test_b4_seen_but_not_validated_items_are_a_limit_without_a_claimed_category(self):
        def fn(d):
            e = claim(d)["evidence"]["population"]
            e.update(total_found=50)  # 44 validated, 6 seen and not validated
        self.assertEqual({"claim-limits-undisclosed", "claim-limits-plain-supported"}, set(ids(fn)))

    def test_b5_prose_in_differences_is_not_disclosure(self):
        def fn(d):
            c = claim(d)
            c["evidence"]["unsupported_count"] = 2
            c["evidence"]["population"]["by_category"]["unsupported"] = 2
            c["reproduction"]["differences"] = "two unsupported items were reported and not validated"
            c["verifier_assessment"]["verdict"] = "SUPPORTED_WITH_CONCERNS"
        self.assertEqual(["claim-limits-undisclosed"], ids(fn))

    def test_b5_every_limit_value_is_derived_and_required(self):
        cases = {
            "unsupported_items": lambda c: c["evidence"].update(unsupported_count=1) or c["evidence"]["population"]["by_category"].update(unsupported=1),
            "narrowed_scope": lambda c: c["evidence"]["check_config"].update(scope="paths"),
            "attribute_overrides": lambda c: c["evidence"]["check_config"].update(attribute_overrides=[{"file": ".gitattributes"}]),
            "items_not_validated": lambda c: c["evidence"]["population"].update(total_found=45),
        }
        for limit, mutate in cases.items():
            with self.subTest(limit):
                def undeclared(d):
                    mutate(claim(d))
                    claim(d)["verifier_assessment"]["verdict"] = "SUPPORTED_WITH_CONCERNS"
                self.assertEqual(["claim-limits-undisclosed"], ids(undeclared))
                def declared(d):
                    undeclared(d)
                    claim(d)["reproduction"]["limits"] = [limit]
                self.assertEqual([], ids(declared))

    def test_r4_unsupported_count_and_category_must_agree(self):
        def fn(d):
            claim(d)["evidence"]["unsupported_count"] = 3
            claim(d)["reproduction"]["limits"] = ["unsupported_items"]
            claim(d)["verifier_assessment"]["verdict"] = "SUPPORTED_WITH_CONCERNS"
        self.assertEqual(["claim-unsupported-count-contradiction"], ids(fn))


class B6OtherToolsAndDodges(unittest.TestCase):
    def other_tool(self, d, exit_status, disp="FAILED"):
        c = claim(d)
        c["reproduction"] = {"method": "exact_author_command", "command_provenance": "repo_tool", "procedure": "git diff --check BASE...HEAD"}
        e = c["evidence"]
        e.update(tool="git diff --check", tool_versions={"git": "2.49.0"}, exit_status=exit_status)
        for k in ("defect_count", "unsupported_count", "record_sha256", "check_config", "changed_subset"):
            e.pop(k, None)
        c.pop("claimed_population")
        c["disposition"] = disp
        if disp == "FAILED":
            d["stages"]["triage"] = TRIAGE
        if disp == "UNKNOWN":
            c.update(reason="the command was not usable")
            c.pop("verifier_assessment")
            d["outstanding_human_decisions"] = ["C1"]

    def test_the_authors_exact_git_diff_check_exit_2_on_a_real_defect_is_failed(self):
        self.assertEqual([], ids(lambda d: self.other_tool(d, 2)))

    def test_any_integer_exit_status_can_be_recorded_for_another_tool(self):
        for status in (5, 127, 255):
            with self.subTest(status):
                self.assertEqual([], ids(lambda d: self.other_tool(d, status, "UNKNOWN")))
        self.assertEqual(["schema-invalid"], ids(lambda d: claim(d)["evidence"].update(exit_status="2")))  # still an integer

    def test_other_tool_rules_reproduced_needs_0_and_failed_needs_nonzero(self):
        self.assertEqual(["claim-reproduced-exit-nonzero"], ids(lambda d: (self.other_tool(d, 2, "REPRODUCED"), claim(d).update(disposition="REPRODUCED"))))
        self.assertEqual([], ids(lambda d: self.other_tool(d, 0, "REPRODUCED")))
        self.assertEqual(["claim-failed-evidence-inconsistent"], ids(lambda d: self.other_tool(d, 0, "FAILED")))

    def test_our_tools_evidence_keeps_the_fields_its_limits_come_from(self):
        # the shared example is diff-check evidence
        for path in (("population", "total_found"), ("population", "by_category"), ("check_config", "attribute_overrides")):
            with self.subTest(path):
                self.assertIn("claim-evidence-record-incomplete", ids(lambda d, p=path: claim(d)["evidence"][p[0]].pop(p[1])))
        self.assertIn("claim-evidence-record-incomplete", ids(lambda d: claim(d)["evidence"].update(check_config={})))
        for key in ("scope", "paths", "unmatched_paths"):  # md-links evidence
            with self.subTest(key):
                def md(d, key=key):
                    c = claim(d)
                    c["scope"]["kind"] = "markdown_links"
                    c["evidence"]["tool"] = "tools/reproduce_claims.py md-links"
                    c["evidence"]["check_config"] = {k: v for k, v in {"scope": "all_markdown_at_head", "paths": [], "unmatched_paths": []}.items() if k != key}
                self.assertIn("claim-evidence-record-incomplete", ids(md))

    def test_another_tools_reproduction_needs_a_recorded_exit_status(self):
        def no_status(d):
            self.other_tool(d, 0, "REPRODUCED")
            claim(d)["evidence"].pop("exit_status")
        self.assertEqual(["claim-reproduced-exit-nonzero"], ids(no_status))

    def test_a_declared_limit_rules_out_plain_supported(self):
        # Codex: a limit listed only in reproduction.limits (not derivable from evidence) still needs a qualified verdict
        def declared(d):
            self.other_tool(d, 0, "REPRODUCED")
            c = claim(d)
            c["evidence"].pop("check_config", None)
            c["reproduction"]["limits"] = ["narrowed_scope"]
            c["verifier_assessment"]["verdict"] = "SUPPORTED"
        self.assertEqual(["claim-limits-plain-supported"], ids(declared))
        def qualified(d):
            declared(d)
            claim(d)["verifier_assessment"]["verdict"] = "SUPPORTED_WITH_CONCERNS"
        self.assertEqual([], ids(qualified))

    def test_other_tool_exit_2_and_3_have_no_special_meaning(self):
        self.assertEqual([], ids(lambda d: self.other_tool(d, 3, "FAILED")))  # exit 3 is a plain failure for another tool, not UNKNOWN-only

    def test_other_tool_still_needs_a_target_population_and_bindings(self):
        def empty(d):
            self.other_tool(d, 2)
            claim(d)["evidence"]["population"].update(count=0, total_found=0)
        self.assertEqual(["claim-failed-evidence-inconsistent"], ids(empty))
        def no_pop(d):
            self.other_tool(d, 0, "REPRODUCED")
            claim(d)["evidence"].pop("population")
        self.assertEqual(["claim-reproduced-empty-population"], ids(no_pop))
        def wrong_repo(d):
            self.other_tool(d, 0, "REPRODUCED")
            claim(d)["evidence"]["ran_in"]["repository"] = "example-org/other"
        self.assertEqual(["claim-evidence-repo-mismatch"], ids(wrong_repo))

    def manual(self, d, verdict="SUPPORTED_WITH_CONCERNS", limits=("manual_inspection",)):
        c = claim(d)
        c["scope"]["kind"] = "markdown_tables"
        c.pop("claimed_population")
        c["reproduction"] = {"method": "manual_inspection", "procedure": "read the tables at head"}
        if limits:
            c["reproduction"]["limits"] = list(limits)
        c["evidence"] = {"source": "independent_run", "execution_kind": "native_delegation", "executed_by_agent_id": "agent-b",
                         "ran_in": c["evidence"]["ran_in"], "observed_result": "read 3 tables", "population": {"unit": "table", "count": 3}, "record_ref": "handoff notes"}
        c["verifier_assessment"]["verdict"] = verdict

    def test_manual_inspection_needs_no_invented_tool_fields_but_never_plain_supported(self):
        self.assertEqual([], ids(self.manual))
        self.assertEqual({"claim-limits-plain-supported"}, set(ids(lambda d: self.manual(d, verdict="SUPPORTED"))))
        self.assertEqual({"claim-limits-undisclosed"}, set(ids(lambda d: self.manual(d, limits=()))))
        self.assertIn("claim-reproduced-empty-population", ids(lambda d: (self.manual(d), claim(d)["evidence"]["population"].update(count=0))))
        self.assertIn("claim-evidence-repo-mismatch", ids(lambda d: (self.manual(d), claim(d)["evidence"]["ran_in"].update(repository="example-org/other"))))
        self.assertIn("claim-reproduced-author-only", ids(lambda d: (self.manual(d), claim(d)["evidence"].update(source="author_reported"))))

    def test_manual_failed_needs_a_recorded_defect(self):
        def fn(d):
            self.manual(d)
            d["stages"]["triage"] = TRIAGE
            claim(d)["disposition"] = "FAILED"
        self.assertEqual(["claim-failed-evidence-inconsistent"], ids(fn))

    # --- dodges: nothing lets reproduce_claims.py evidence skip its record fields -----------------

    def strip_record(self, d):
        e = claim(d)["evidence"]
        for k in ("tool_versions", "defect_count", "unsupported_count", "record_sha256", "check_config", "changed_subset", "exit_status"):
            e.pop(k, None)

    def test_omitting_the_tool_name_does_not_skip_the_record_fields(self):
        def fn(d):
            self.strip_record(d)
            claim(d)["evidence"].pop("tool")
        self.assertIn("claim-evidence-tool-unrecognized", ids(fn))  # bounded_equivalent + known_tool, no tool

    def test_misspelling_or_rewording_the_tool_name_does_not_skip_the_record_fields(self):
        for name in ("tools/reproduce_claim.py diff-check", "reproduce_claims diff-check", "Tools/Reproduce_Claims.py diff-check", "tools/reproduce_claims.py diff-check ", "python tools/reproduce_claims.py diff-check"):
            with self.subTest(name):
                def fn(d):
                    self.strip_record(d)
                    claim(d)["evidence"]["tool"] = name
                self.assertIn("claim-evidence-tool-unrecognized", ids(fn))

    def test_another_provenance_or_manual_method_cannot_hide_a_mention_of_the_tool(self):
        def fn(d):
            self.strip_record(d)
            c = claim(d)
            c["evidence"].pop("tool")
            c["reproduction"] = {"method": "manual_inspection", "procedure": "ran tools/reproduce_claims.py by hand", "limits": ["manual_inspection"]}
            c["verifier_assessment"]["verdict"] = "SUPPORTED_WITH_CONCERNS"
        self.assertIn("claim-evidence-tool-unrecognized", ids(fn))
        def known(d):
            self.manual(d)
            claim(d)["reproduction"]["command_provenance"] = "known_tool"
        self.assertIn("claim-evidence-tool-unrecognized", ids(known))

    def test_a_recognized_tool_cannot_skip_fields_and_cannot_invent_a_status(self):
        for key in ("tool_versions", "exit_status", "defect_count", "unsupported_count", "record_sha256", "check_config"):
            with self.subTest(key):
                self.assertIn("claim-evidence-record-incomplete", ids(lambda d: claim(d)["evidence"].pop(key)))
        self.assertIn("claim-evidence-record-incomplete", ids(lambda d: claim(d)["evidence"].update(exit_status=7)))

    def test_limit_of_the_dodge_check_is_documented_not_hidden(self):
        # A run that really used our tool but is recorded as an unrelated, correctly named repository tool with a manual
        # method is accepted as a manual inspection: it still carries no plain SUPPORTED and needs a population. The
        # checker cannot know which program ran.
        def fn(d):
            self.manual(d)
            claim(d)["evidence"]["tool"] = "in-house link checker"
        self.assertEqual([], ids(fn))


class R1Mapping(Repo):
    """Follow the mapping documented in tools/reproduce_claims.py literally, for tool exits 0 to 3."""

    @staticmethod
    def documented_pairs():
        doc = (ROOT / "tools/reproduce_claims.py").read_text(encoding="utf-8")
        pairs = re.findall(r"record\.(\w+)\s*->\s*evidence\.(\w+)", doc)
        assert {s for s, _ in pairs} >= {"tool", "tool_versions", "exit_status", "observed_result", "ran_in", "population", "changed_subset", "check_config",
                                         "defect_count", "unsupported_count", "record_sha256"}, pairs
        return pairs

    def literal(self, record):
        evidence = {"source": "independent_run", "execution_kind": "native_delegation", "executed_by_agent_id": "agent-b", "record_ref": "executor handoff artifact"}
        for src, dst in self.documented_pairs():
            evidence[dst] = record[src]
        return evidence

    def claim(self, record, disp, kind, **extra):
        c = claim_from_record("C1", record, disp, kind=kind, verdict=extra.pop("verdict", "SUPPORTED_WITH_CONCERNS"), limits=extra.pop("limits", None), **extra)
        c["evidence"] = self.literal(record)
        return c

    def test_exit_0_clean(self):
        repo, b, h = self.repo({"README.md": "# D\n", "p.md": "# P\n"}, {"g.md": "# G\n[a](p.md)\n"})
        code, rec = run_tool_subprocess(repo, "md-links", b, h)
        self.assertEqual(0, code)
        self.assertEqual([], self.check(b, h, [self.claim(rec, "REPRODUCED", "markdown_links", verdict="SUPPORTED")]).rule_ids)

    def test_exit_1_defects(self):
        repo, b, h = self.repo({"README.md": "# D\n"}, {"g.md": "# G\n[a](gone.md)\n"})
        code, rec = run_tool_subprocess(repo, "md-links", b, h)
        self.assertEqual(1, code)
        ledger = team_ledger(b, h, [self.claim(rec, "FAILED", "markdown_links", verdict="SUPPORTED")])
        ledger["stages"]["triage"] = TRIAGE
        self.assertEqual([], checker.check_ledger(ledger).rule_ids)

    def test_exit_2_null_population(self):
        repo, b, h = self.repo({"README.md": "# D\n"}, {"g.md": "# G\n"})
        code, rec = run_tool_subprocess(repo, "md-links", "0" * 40, h)
        self.assertEqual(2, code)
        self.assertIsNone(rec["population"])
        c = self.claim(rec, "BLOCKED", "markdown_links", verdict=None, reason="base revision cannot be resolved", missing_prerequisite=rec["missing_prerequisite"])
        self.assertIsNone(c["evidence"]["population"])
        self.assertEqual([], self.check(b, h, [c], decisions=["C1: base revision cannot be resolved"]).rule_ids)

    def test_exit_3_empty_population(self):
        repo, b, h = self.repo({"a.txt": "x\n"}, {"b.txt": "y\n"})
        code, rec = run_tool_subprocess(repo, "md-tables", b, h)
        self.assertEqual(3, code)
        c = self.claim(rec, "UNKNOWN", "markdown_tables", verdict=None, reason="no Markdown table exists")
        self.assertEqual([], self.check(b, h, [c], decisions=["C1: no table"]).rule_ids)

    def test_skill_and_executor_role_point_to_the_mapping_and_the_categories(self):
        for rel in (".agents/skills/qa-agent-team/SKILL.md", ".agents/roles/test-executor.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("tools/reproduce_claims.py", text, rel)
            self.assertIn("mapping", text.lower(), rel)
            self.assertIn("--repo", (ROOT / ".agents/skills/qa-agent-team/SKILL.md").read_text(encoding="utf-8"))
        skill = (ROOT / ".agents/skills/qa-agent-team/SKILL.md").read_text(encoding="utf-8")
        for category in ("file_target", "external_not_fetched", "added_line", "total_found", "validated"):
            self.assertIn(category, skill)


class R3R5Advisories(unittest.TestCase):
    def test_r3_a_number_in_the_claim_text_without_a_claimed_population_warns(self):
        d = base()
        claim(d)["text"] = "42 links checked"
        claim(d).pop("claimed_population")
        self.assertEqual(["claim-count-not-recorded"], checker.check_ledger(d).warning_ids)
        d2 = base()
        claim(d2)["text"] = "42 links checked"
        self.assertEqual([], checker.check_ledger(d2).warning_ids)

    def test_r5_a_stale_unknown_claim_keeps_the_verifiers_old_head_assessment(self):
        def fn(d):
            gap(d)
            claim(d)["verifier_assessment"] = {"agent_id": "agent-c", "verdict": "SUPPORTED", "revision_checked": "4" * 40}
        self.assertEqual([], ids(fn))
        def backing(d):
            claim(d)["verifier_assessment"]["revision_checked"] = "4" * 40
        self.assertEqual(["claim-verifier-revision-mismatch"], ids(backing))

    def test_a5_refuted_verdict_in_an_incomplete_report_warns(self):
        d = base()
        d["completion_claimed"] = False
        claim(d)["verifier_assessment"]["verdict"] = "REFUTED"
        self.assertEqual(["claim-reproduced-refuted-open"], checker.check_ledger(d).warning_ids)

    def test_a2_ids_need_a_digit_and_a3_filler_text_is_rejected(self):
        self.assertEqual(["schema-invalid"], ids(lambda d: claim(d).update(id="a")))
        for key, value in (("count_note", "."), ("reason", "--")):
            with self.subTest(key):
                def fn(d):
                    gap(d, "UNKNOWN")
                    claim(d)[key] = value
                self.assertEqual({"schema-invalid"}, set(ids(fn)))
        self.assertEqual({"schema-invalid"}, set(ids(lambda d: claim(d)["evidence"].update(record_ref="."))))
        self.assertEqual({"schema-invalid"}, set(ids(lambda d: d["claims_extraction"].update(sources_examined=["-"]))))

    def test_a6_category_missing_is_reported_as_a_count_mismatch(self):
        self.assertEqual(["claim-count-mismatch"], ids(lambda d: claim(d)["claimed_population"].update(category="file_target", unit="link", count=1)))

    def test_a6_not_distinct_is_not_covered_by_the_binding_rules(self):
        """The assessor may be bound to the verify stage and the executor to the execute stage, and one agent may still be both
        when no distinct verifier is claimed and the report is incomplete. Only claim-verifier-not-distinct sees it."""
        def fn(d):
            d["completion_claimed"] = False
            d["distinct_verifier_claimed"] = False
            d["stages"]["verify"]["agent_id"] = "agent-b"
            claim(d)["verifier_assessment"]["agent_id"] = "agent-b"
        self.assertEqual(["claim-verifier-not-distinct"], ids(fn))


class R6SurvivingMutations(unittest.TestCase):
    """One test per mutation the reviewer found surviving."""

    def test_excluded_claims_must_be_listed_under_completion(self):
        def fn(d):
            gap(d, "EXCLUDED", listed=False)
        self.assertEqual(["claim-gap-not-listed"], ids(fn))

    def test_a_null_evidence_revision_is_not_the_target_head(self):
        self.assertEqual(["claim-evidence-stale-head"], ids(lambda d: claim(d)["evidence"]["ran_in"].update(head_revision=None)))
        self.assertEqual(["claim-evidence-base-mismatch"], ids(lambda d: claim(d)["evidence"]["ran_in"].update(base_revision=None)))

    def test_author_only_evidence_cannot_back_failed(self):
        def fn(d):
            d["stages"]["triage"] = TRIAGE
            claim(d).update(disposition="FAILED", evidence={"source": "author_reported", "observed_result": "author saw failures"})
        self.assertEqual(["claim-reproduced-author-only"], ids(fn))

    def test_failed_needs_a_verifier_assessment(self):
        def fn(d):
            failed(d)
            claim(d).pop("verifier_assessment")
        self.assertEqual(["claim-verifier-assessment-missing"], ids(fn))

    def test_failed_needs_defects_and_a_population(self):
        def no_defects(d):
            failed(d)
            claim(d)["evidence"]["defect_count"] = 0
        self.assertEqual(["claim-failed-evidence-inconsistent"], ids(no_defects))
        def empty(d):
            failed(d)
            claim(d)["evidence"]["population"].update(count=0, total_found=0)
            claim(d).pop("claimed_population")
        self.assertEqual(["claim-failed-evidence-inconsistent"], ids(empty))

    def test_duplicate_ids_are_compared_case_insensitively(self):
        def fn(d):
            dup = copy.deepcopy(claim(d))
            dup["id"] = "c1"
            d["validation_claims"].append(dup)
        self.assertEqual(["claim-id-duplicate"], ids(fn))

    def test_not_assessed_with_claims_present_is_inconsistent(self):
        def fn(d):
            d["claims_extraction"] = {"status": "not_assessed", "reason": "not read"}
        self.assertEqual({"claim-extraction-missing", "claim-extraction-inconsistent"}, set(ids(fn)))
        self.assertEqual(["claim-extraction-inconsistent"], ids(fn, completion=False))

    def test_evidence_is_not_bound_when_the_execute_stage_did_not_run(self):
        def fn(d):
            d["distinct_verifier_claimed"] = False
            d["stages"]["execute"] = {"disposition": "BLOCKED", "reason": "no sandbox"}
        self.assertEqual(["claim-evidence-agent-mismatch"], ids(fn, completion=False))

    def test_validated_means_the_validated_count_not_total_found(self):
        def fn(d):
            claim(d)["evidence"]["population"].update(count=40, total_found=44)
            claim(d)["claimed_population"] = {"category": "validated", "unit": "added_line", "count": 44}
            claim(d)["reproduction"]["limits"] = ["items_not_validated"]
            claim(d)["verifier_assessment"]["verdict"] = "SUPPORTED_WITH_CONCERNS"
        self.assertEqual(["claim-count-mismatch"], ids(fn))


if __name__ == "__main__":
    unittest.main()


class RoundTwo(unittest.TestCase):
    """Verifier round 2 (RQ1 to RQ4): relabelling by any tool, repository dodge, survivors, FAILED with a refuted verdict."""

    @staticmethod
    def to_gap(d, disp="EXCLUDED", **evidence):
        gap(d, disp, keep_evidence=True)
        claim(d)["evidence"].update(evidence)

    def test_rq1_defects_from_any_tool_cannot_be_relabelled(self):
        for tool, extra in (("link-checker", {}), ("git diff --check", {}), ("rc diff-check", {})):
            with self.subTest(tool):
                found = ids(lambda d: self.to_gap(d, tool=tool, exit_status=1, defect_count=4))
                self.assertIn("claim-failure-relabelled", found)  # known_tool provenance under another name is also rejected
                self.assertEqual({"claim-failure-relabelled", "claim-evidence-tool-unrecognized"}, set(found))
        def manual(d):
            self.to_gap(d, "UNKNOWN", defect_count=2)
            claim(d)["reproduction"] = {"method": "manual_inspection", "procedure": "read the lines", "limits": ["manual_inspection"]}
            for k in ("tool", "tool_versions", "exit_status", "unsupported_count", "record_sha256", "check_config", "changed_subset"):
                claim(d)["evidence"].pop(k, None)
        self.assertEqual(["claim-failure-relabelled"], ids(manual))

    def test_rq1_our_tool_exit_1_without_a_defect_count_and_defects_at_exit_0_are_both_failures(self):
        self.assertEqual(["claim-failure-relabelled"], ids(lambda d: self.to_gap(d, exit_status=1, defect_count=0)))  # exit 1 only
        self.assertEqual(["claim-failure-relabelled"], ids(lambda d: self.to_gap(d, exit_status=0, defect_count=3)))  # defects only

    def test_one_defect_or_a_missing_head_is_still_a_failure(self):
        self.assertEqual(["claim-failure-relabelled"], ids(lambda d: self.to_gap(d, exit_status=0, defect_count=1)))
        for disp in ("EXCLUDED", "UNKNOWN", "BLOCKED"):
            with self.subTest(disp):
                def no_head(d, disp=disp):
                    self.to_gap(d, disp, exit_status=1, defect_count=3)
                    claim(d)["evidence"]["ran_in"]["head_revision"] = None
                self.assertEqual(["claim-failure-relabelled"], ids(no_head))

    def test_rq1_a_clean_run_or_an_old_head_run_is_not_a_failure(self):
        self.assertEqual([], ids(lambda d: self.to_gap(d, "UNKNOWN")))
        def old(d):
            self.to_gap(d, "UNKNOWN", defect_count=3, exit_status=1)
            claim(d)["evidence"]["ran_in"]["head_revision"] = "3" * 40
        self.assertEqual(["claim-evidence-stale-head"], ids(old))

    def test_rq2_changing_the_repository_cannot_hide_a_failure_and_is_itself_rejected(self):
        for disp in ("EXCLUDED", "UNKNOWN"):
            with self.subTest(disp):
                found = set(ids(lambda d: self.to_gap(d, disp, exit_status=1, defect_count=4, ran_in={**claim(d)["evidence"]["ran_in"], "repository": "example-org/elsewhere"})))
                self.assertEqual({"claim-failure-relabelled", "claim-evidence-repo-mismatch"}, found)
        self.assertEqual(["claim-evidence-repo-mismatch"], ids(lambda d: self.to_gap(d, "UNKNOWN", ran_in={**claim(d)["evidence"]["ran_in"], "repository": "example-org/elsewhere"})))

    def test_rq3_seen_but_unsupported_items_are_not_also_not_validated(self):
        def fn(d):  # the verifier's real diff-check case: validated 1, seen 2, one of them unsupported
            e = claim(d)["evidence"]
            e["population"].update(count=1, total_found=2)
            e["population"]["by_category"].update(added_line=1, unsupported=1)
            e["unsupported_count"] = 1
            claim(d).pop("claimed_population")
            claim(d)["reproduction"]["limits"] = ["unsupported_items"]
            claim(d)["verifier_assessment"]["verdict"] = "SUPPORTED_WITH_CONCERNS"
        self.assertEqual([], ids(fn))

    def test_rq3_a_count_claimed_on_unsupported_items_is_not_validated(self):
        def fn(d):
            e = claim(d)["evidence"]
            e["unsupported_count"] = 2
            e["population"]["by_category"]["unsupported"] = 2
            claim(d)["claimed_population"] = {"category": "unsupported", "unit": "item", "count": 2}
            claim(d)["reproduction"]["limits"] = ["unsupported_items"]
            claim(d)["verifier_assessment"]["verdict"] = "SUPPORTED_WITH_CONCERNS"
        self.assertEqual(["claim-limits-undisclosed"], ids(fn))  # items_not_validated is missing

    def test_rq3_by_category_unsupported_counts_without_an_unsupported_count(self):
        def fn(d):
            e = claim(d)["evidence"]
            e.update(tool="other-checker", exit_status=0)
            for k in ("unsupported_count", "tool_versions", "defect_count", "record_sha256", "check_config", "changed_subset"):
                e.pop(k, None)
            e["population"]["by_category"]["unsupported"] = 2
            claim(d)["reproduction"] = {"method": "exact_author_command", "command_provenance": "repo_tool", "procedure": "other-checker"}
            claim(d)["verifier_assessment"]["verdict"] = "SUPPORTED_WITH_CONCERNS"
            claim(d).pop("claimed_population")
        self.assertEqual(["claim-limits-undisclosed"], ids(fn))

    def test_rq3_failed_from_another_tool_needs_an_exit_status(self):
        def fn(d):
            failed(d)
            e = claim(d)["evidence"]
            e["tool"] = "other-checker"
            for k in ("exit_status", "tool_versions", "defect_count", "unsupported_count", "record_sha256", "check_config", "changed_subset"):
                e.pop(k, None)
            claim(d)["reproduction"] = {"method": "exact_author_command", "command_provenance": "repo_tool", "procedure": "other-checker"}
            claim(d).pop("claimed_population")
        self.assertEqual(["claim-failed-evidence-inconsistent"], ids(fn))

    def test_rq3_reproduced_from_another_tool_with_exit_5_is_rejected(self):
        def fn(d):
            e = claim(d)["evidence"]
            e.update(tool="other-checker", exit_status=5)
            for k in ("tool_versions", "defect_count", "unsupported_count", "record_sha256", "check_config", "changed_subset"):
                e.pop(k, None)
            claim(d)["reproduction"] = {"method": "exact_author_command", "command_provenance": "repo_tool", "procedure": "other-checker"}
            claim(d).pop("claimed_population")
        self.assertEqual(["claim-reproduced-exit-nonzero"], ids(fn))

    def test_rq3_exit_4_is_not_a_status_of_our_tool(self):
        self.assertIn("claim-evidence-record-incomplete", ids(lambda d: claim(d)["evidence"].update(exit_status=4)))

    def test_rq3_a_manual_method_with_a_full_tool_record_is_tool_evidence(self):
        """The recognized tool wins over the declared method: no manual_inspection limit is required or implied."""
        self.assertEqual([], ids(lambda d: claim(d).update(reproduction={"method": "manual_inspection", "procedure": "read the record"})))

    def test_rq3_a_single_digit_in_the_claim_text_warns(self):
        d = base()
        claim(d)["text"] = "3 tables are fine"
        claim(d).pop("claimed_population")
        self.assertEqual(["claim-count-not-recorded"], checker.check_ledger(d).warning_ids)

    def test_rq4_a_refuted_failed_claim_must_be_listed_under_completion(self):
        for verdict in ("REFUTED", "INSUFFICIENT_EVIDENCE"):
            with self.subTest(verdict):
                def fn(d):
                    failed(d)
                    claim(d)["verifier_assessment"]["verdict"] = verdict
                self.assertEqual(["claim-failed-refuted-not-listed"], ids(fn))
                def listed(d):
                    fn(d)
                    d["outstanding_human_decisions"] = ["C1: verifier disputes the failure"]
                self.assertEqual([], ids(listed))
                self.assertEqual([], ids(fn, completion=False))

    def test_small_the_tool_name_must_match_in_full(self):
        for name in ("tools/reproduce_claims.py diff-check\n", "tools/reproduce_claims.py diff-check --paths x"):
            with self.subTest(repr(name)):
                self.assertIn("claim-evidence-tool-unrecognized", ids(lambda d: claim(d)["evidence"].update(tool=name)))
