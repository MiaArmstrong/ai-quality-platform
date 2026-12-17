"""End-to-end tests for the claim ledger (issue #14, PR 2).

A real synthetic git repository is built, a real PR 1 tool runs against it, the record is mapped into
a ledger claim as documented, and the report checker is asked. The positive case must be accepted; author-only
evidence, an omitted run, a stale head, an altered count and every other tampering listed below must be
rejected for the expected rule id. None of this proves a tool ran in a real review: the checker reads what
the ledger says (see tools/check_qa_team_report.py).

Acceptance criteria of issue #14 covered here (AC1..AC8 are the eight checkboxes in order):
AC1 claim has a check and a disposition, author claim alone never independent: test_author_only_*, test_every_claim_has_disposition
AC2 independent evaluation of files and diff, base/head recorded, clean working tree no proof: test_positive_*, test_whitespace_*
AC3 absent helper => equivalent check or specific blocked prerequisite, never HUMAN: test_absent_helper_*, test_blocked_*
AC4 scope, unsupported syntax, claimed count vs counted population: test_unsupported_*, test_altered_count_*, test_count_note_*
AC5 seeded defects and empty populations detected: test_broken_link_*, test_empty_population_*
AC6 limitation/stale evidence prevents blanket conclusion: test_stale_head_*, test_blocked_*, test_gaps_must_be_listed
AC7 verifier checks revision, scope and support: test_verifier_*
AC8 final report separates author-reported, reproduced, gaps: test_report_parts_*; generic repo: test_renamed_repository_*
"""

from __future__ import annotations

import copy
import json
import unittest

from tests.claim_ledger_support import (
    COMPLETE_EXAMPLE, EXECUTOR, VERIFIER, claim_from_record, evidence_from_record, run_tool_subprocess, team_ledger,
)
from tests.claims_support import LABEL, SyntheticRepo, pr_repo, run_check
from tools import check_qa_team_report as checker

LINKS_42 = "# Guide\n\n" + "".join(f"[page {i}](page.md)\n" for i in range(42))
DOCS = {"README.md": "# Docs\n", "page.md": "# Page\n"}


class EndToEnd(unittest.TestCase):
    def repo(self, base_files=None, pr_files=None):
        repo, base, head = pr_repo(base_files or DOCS, pr_files or {"guide.md": LINKS_42})
        self.addCleanup(repo.close)
        return repo, base, head

    def links_claim(self, repo, base, head, claimed=42, **overrides):
        code, record = run_tool_subprocess(repo, "md-links", base, head, "--claimed", f"file_target={claimed}")
        claim = claim_from_record("C1", record, "REPRODUCED", kind="markdown_links",
                                  claimed={"category": "file_target", "unit": "link", "count": claimed}, **overrides)
        return code, record, claim

    def check(self, ledger):
        return checker.check_ledger(ledger)

    # ---- AC2: positive, from a real run -------------------------------------------------

    def test_positive_real_tool_record_is_accepted(self):
        repo, base, head = self.repo()
        code, record, claim = self.links_claim(repo, base, head)
        self.assertEqual(0, code)
        self.assertEqual(42, record["population"]["by_category"]["file_target"])  # counted by the tool, not assumed
        self.assertEqual([base, head], [record["ran_in"]["base_revision"], record["ran_in"]["head_revision"]])
        result = self.check(team_ledger(base, head, [claim]))
        self.assertEqual([], result.rule_ids)
        self.assertEqual("PASS", result.verdict)
        self.assertEqual([], result.warning_ids)

    def test_positive_whitespace_claim_uses_the_pr_diff_not_the_working_tree(self):
        repo, base, head = self.repo({"a.md": "# A\n"}, {"a.md": "# A\ntrailing space \n"})
        # The checkout is clean at head, so a working-tree diff would be empty and pass.
        self.assertEqual("", repo.git("status", "--porcelain"))
        code, record = run_tool_subprocess(repo, "diff-check", base, head)
        self.assertEqual(1, code)
        self.assertGreaterEqual(record["defect_count"], 1)
        claim = claim_from_record("C1", record, "REPRODUCED", kind="whitespace_diff")
        self.assertIn("claim-reproduced-exit-nonzero", self.check(team_ledger(base, head, [claim])).rule_ids)
        # Honest disposition: the author's "whitespace is clean" claim FAILED when reproduced.
        failed = claim_from_record("C1", record, "FAILED", kind="whitespace_diff")
        ledger = team_ledger(base, head, [failed])
        ledger["stages"]["triage"] = {"disposition": "RAN", "role": "failure_triage_analyst", "model": "m", "agent_id": "agent-t", "execution_kind": "native_delegation"}
        self.assertEqual([], self.check(ledger).rule_ids)

    def test_every_claim_has_disposition_and_evidence_maps_to_the_documented_fields(self):
        repo, base, head = self.repo()
        _, record, claim = self.links_claim(repo, base, head)
        mapping = {"tool": "tool", "tool_versions": "tool_versions", "exit_status": "exit_status", "observed_result": "observed_result",
                   "defect_count": "defect_count", "unsupported_count": "unsupported_count", "record_sha256": "record_sha256",
                   "check_config": "check_config", "changed_subset": "changed_subset", "population": "population"}
        for ledger_key, record_key in mapping.items():
            self.assertEqual(record[record_key], claim["evidence"][ledger_key], ledger_key)
        for key in ("repository", "base_revision", "head_revision", "merge_base"):
            self.assertEqual(record["ran_in"][key], claim["evidence"]["ran_in"][key])
        self.assertIn(claim["disposition"], ("REPRODUCED", "FAILED", "BLOCKED", "UNKNOWN", "EXCLUDED"))

    # ---- AC1: author-only evidence ------------------------------------------------------

    def test_author_only_evidence_cannot_become_independent(self):
        repo, base, head = self.repo()
        _, _, claim = self.links_claim(repo, base, head)
        claim["evidence"] = {"source": "author_reported", "observed_result": "author says 42 links checked"}
        result = self.check(team_ledger(base, head, [claim]))
        self.assertEqual(["claim-reproduced-author-only"], result.rule_ids)

    def test_omitted_run_is_rejected_or_must_be_reported_as_a_gap(self):
        repo, base, head = self.repo()
        _, _, claim = self.links_claim(repo, base, head)
        del claim["evidence"]  # the executor never ran the tool but the claim still says REPRODUCED
        self.assertEqual(["schema-invalid"], self.check(team_ledger(base, head, [claim])).rule_ids)
        # The honest alternative: UNKNOWN with a reason, listed for the human.
        claim.update(disposition="UNKNOWN", reason="the executor did not run the link check")
        claim.pop("verifier_assessment")
        self.assertEqual(["claim-gap-not-listed"], self.check(team_ledger(base, head, [claim])).rule_ids)
        self.assertEqual([], self.check(team_ledger(base, head, [claim], decisions=["C1: the executor did not run the link check"])).rule_ids)

    def test_a_completion_claim_without_claim_extraction_is_rejected(self):
        """AC1: intake must account for author claims; skipping extraction cannot be silent."""
        repo, base, head = self.repo()
        _, _, claim = self.links_claim(repo, base, head)
        ledger = team_ledger(base, head, [claim])
        ledger.pop("claims_extraction"); ledger.pop("validation_claims")
        self.assertEqual(["claim-extraction-missing"], self.check(ledger).rule_ids)

    # ---- AC6: stale head, blocked --------------------------------------------------------

    def test_stale_head_evidence_is_rejected_and_kept_only_as_unknown(self):
        repo, base, head = self.repo()
        _, record, claim = self.links_claim(repo, base, head)
        new_head = repo.commit({"extra.md": "# Extra\n"}, "a later push")
        self.assertNotEqual(head, new_head)
        stale = team_ledger(base, new_head, [copy.deepcopy(claim)])
        stale["checks"][0]["ran_in"]["revision"] = new_head
        stale["validation_claims"][0]["verifier_assessment"]["revision_checked"] = new_head
        self.assertEqual(["claim-evidence-stale-head"], self.check(stale).rule_ids)
        # The verifier also records what it inspected: an old head is its own finding.
        old_verifier = team_ledger(base, new_head, [copy.deepcopy(claim)])
        old_verifier["checks"][0]["ran_in"]["revision"] = new_head
        self.assertIn("claim-verifier-revision-mismatch", self.check(old_verifier).rule_ids)
        # Honest: UNKNOWN, stale evidence kept, listed.
        honest = copy.deepcopy(claim)
        honest.update(disposition="UNKNOWN", reason="the PR head moved after the run", stale_evidence={"ran_in": claim["evidence"]["ran_in"], "record_ref": claim["evidence"]["record_ref"]})
        honest.pop("evidence"); honest.pop("verifier_assessment")
        ledger = team_ledger(base, new_head, [honest], decisions=["C1: re-run after the head moved"])
        ledger["checks"][0]["ran_in"]["revision"] = new_head
        self.assertEqual([], self.check(ledger).rule_ids)

    # ---- AC4: altered counts and scope -------------------------------------------------------

    def test_altered_count_is_rejected_unless_explained(self):
        repo, base, head = self.repo({"README.md": "# Docs\n", "page.md": "# Page\n"}, {"guide.md": "# Guide\n\n" + "".join(f"[p {i}](page.md)\n" for i in range(38))})
        code, record = run_tool_subprocess(repo, "md-links", base, head, "--claimed", "file_target=42")
        self.assertEqual(38, record["population"]["by_category"]["file_target"])
        self.assertFalse(record["claimed_comparison"][0]["match"])
        claim = claim_from_record("C1", record, "REPRODUCED", kind="markdown_links", claimed={"category": "file_target", "unit": "link", "count": 42})
        self.assertEqual(["claim-count-mismatch"], self.check(team_ledger(base, head, [claim])).rule_ids)
        claim["count_note"] = "the author counted 42; the tool found 38 file-target links (the other 4 were counted by the author as anchors)"
        result = self.check(team_ledger(base, head, [claim]))
        self.assertEqual([], result.rule_ids)
        self.assertEqual(["claim-count-differs-noted"], result.warning_ids)

    def test_count_is_compared_with_the_same_category_only(self):
        repo, base, head = self.repo()
        _, record, claim = self.links_claim(repo, base, head)
        # 42 external URLs claimed, but the run counted none: the file_target total must not satisfy this.
        claim["claimed_population"] = {"category": "external_not_fetched", "unit": "link", "count": 42}
        # a count claimed on links that are never fetched is also a limit (items_not_validated), so it needs listing
        self.assertEqual({"claim-count-mismatch", "claim-limits-undisclosed", "claim-limits-plain-supported"}, set(self.check(team_ledger(base, head, [claim])).rule_ids))
        claim["claimed_population"] = {"category": "image", "unit": "link", "count": 3}
        claim["evidence"]["population"]["by_category"].pop("image")
        self.assertEqual(["claim-count-mismatch"], self.check(team_ledger(base, head, [claim])).rule_ids)  # a category the run never counted

    def test_unsupported_syntax_must_be_disclosed_and_is_never_plain_supported(self):
        files = {"guide.md": "# Guide\n\n[a](page.md)\n<a href=\"mailto:x@example.invalid\">m</a>\n\n<div>\n[x](page.md)\n</div>\n"}
        repo, base, head = self.repo(DOCS, files)
        _, record = run_tool_subprocess(repo, "md-links", base, head)
        self.assertGreater(record["unsupported_count"], 0)
        expected = ["unsupported_items", "items_not_validated"]  # an unsupported item and a seen-but-not-fetched URL
        undisclosed = claim_from_record("C1", record, "REPRODUCED", kind="markdown_links", verdict="SUPPORTED_WITH_CONCERNS")
        undisclosed["reproduction"]["differences"] = "unsupported items and an external URL were reported, not validated"  # prose is not read
        self.assertEqual(["claim-limits-undisclosed"], self.check(team_ledger(base, head, [undisclosed])).rule_ids)
        plain = claim_from_record("C1", record, "REPRODUCED", kind="markdown_links", verdict="SUPPORTED", limits=expected)
        self.assertEqual(["claim-limits-plain-supported"], self.check(team_ledger(base, head, [plain])).rule_ids)
        honest = claim_from_record("C1", record, "REPRODUCED", kind="markdown_links", verdict="SUPPORTED_WITH_CONCERNS", limits=expected)
        self.assertEqual([], self.check(team_ledger(base, head, [honest])).rule_ids)

    # ---- AC5: seeded defects and empty populations -------------------------------------------

    def test_broken_link_is_a_failure_not_a_reproduction(self):
        repo, base, head = self.repo(DOCS, {"guide.md": "# G\n\n[gone](missing.md)\n"})
        code, record = run_tool_subprocess(repo, "md-links", base, head)
        self.assertEqual(1, code)
        self.assertGreaterEqual(record["defect_count"], 1)
        claim = claim_from_record("C1", record, "REPRODUCED", kind="markdown_links")
        self.assertEqual({"claim-reproduced-exit-nonzero", "claim-reproduced-has-defects"}, set(self.check(team_ledger(base, head, [claim])).rule_ids))
        failed = claim_from_record("C1", record, "FAILED", kind="markdown_links")
        self.assertEqual(["claim-failed-without-triage"], self.check(team_ledger(base, head, [failed])).rule_ids)

    def test_empty_population_is_unknown_never_reproduced(self):
        repo, base, head = self.repo({"data.txt": "x\n"}, {"note.txt": "y\n"})  # no Markdown at all
        code, record = run_tool_subprocess(repo, "md-tables", base, head)
        self.assertEqual(3, code)
        self.assertEqual(0, record["population"]["count"])
        claim = claim_from_record("C1", record, "REPRODUCED", kind="markdown_tables")
        ids = set(self.check(team_ledger(base, head, [claim])).rule_ids)
        self.assertEqual({"claim-reproduced-exit-nonzero", "claim-reproduced-empty-population", "claim-exit-disposition-mismatch"}, ids)
        unknown = claim_from_record("C1", record, "UNKNOWN", kind="markdown_tables", verdict=None, reason="no Markdown table exists in the checked files")
        self.assertEqual([], self.check(team_ledger(base, head, [unknown], decisions=["C1 table claim has no table to check"])).rule_ids)

    # ---- AC3: absent helper, blocked prerequisite -----------------------------------------

    def test_blocked_prerequisite_is_recorded_not_human(self):
        repo, base, head = self.repo()
        code, record = run_tool_subprocess(repo, "md-links", "0" * 40, head)
        self.assertEqual(2, code)
        self.assertEqual("unresolved_revision", record["missing_prerequisite"])
        blocked = claim_from_record("C1", record, "BLOCKED", kind="markdown_links", verdict=None, reason="base revision cannot be resolved",
                                    missing_prerequisite=record["missing_prerequisite"])
        blocked["evidence"]["ran_in"].update(base_revision=None)
        ledger = team_ledger(base, head, [blocked], decisions=["C1: base revision cannot be resolved"])
        self.assertEqual([], self.check(ledger).rule_ids)
        # exit 2 can never be a REPRODUCED claim
        wrong = copy.deepcopy(blocked); wrong["disposition"] = "EXCLUDED"; wrong.pop("missing_prerequisite")
        self.assertEqual(["claim-exit-disposition-mismatch"], self.check(team_ledger(base, head, [wrong], decisions=["C1 excluded"])).rule_ids)

    def test_absent_helper_is_a_bounded_equivalent_with_stated_differences(self):
        repo, base, head = self.repo()
        _, _, claim = self.links_claim(repo, base, head)
        claim["reproduction"].pop("differences")
        self.assertEqual(["claim-equivalent-scope-undisclosed"], self.check(team_ledger(base, head, [claim])).rule_ids)

    def test_gaps_must_be_listed(self):
        repo, base, head = self.repo()
        _, record, claim = self.links_claim(repo, base, head)
        gap = claim_from_record("C1", record, "UNKNOWN", kind="markdown_links", verdict=None, reason="not run")
        gap.pop("evidence")
        self.assertEqual(["claim-gap-not-listed"], self.check(team_ledger(base, head, [gap])).rule_ids)

    # ---- AC7: verifier ---------------------------------------------------------------------------

    def test_verifier_must_assess_inspect_the_head_and_not_be_the_executor(self):
        repo, base, head = self.repo()
        _, record, claim = self.links_claim(repo, base, head)
        missing = copy.deepcopy(claim); missing.pop("verifier_assessment")
        self.assertEqual(["claim-verifier-assessment-missing"], self.check(team_ledger(base, head, [missing])).rule_ids)
        old = copy.deepcopy(claim); old["verifier_assessment"]["revision_checked"] = base
        self.assertEqual(["claim-verifier-revision-mismatch"], self.check(team_ledger(base, head, [old])).rule_ids)
        refuted = copy.deepcopy(claim); refuted["verifier_assessment"]["verdict"] = "REFUTED"
        self.assertEqual(["claim-reproduced-refuted-completion"], self.check(team_ledger(base, head, [refuted])).rule_ids)
        wrong = copy.deepcopy(claim); wrong["verifier_assessment"]["agent_id"] = "agent-z"
        self.assertEqual(["claim-verifier-agent-mismatch"], self.check(team_ledger(base, head, [wrong])).rule_ids)

    def test_evidence_must_come_from_the_execute_stage_in_the_target(self):
        repo, base, head = self.repo()
        _, record, claim = self.links_claim(repo, base, head)
        other = copy.deepcopy(claim); other["evidence"]["executed_by_agent_id"] = "agent-x"
        self.assertEqual(["claim-evidence-agent-mismatch"], self.check(team_ledger(base, head, [other])).rule_ids)
        mock = copy.deepcopy(claim); mock["evidence"]["execution_kind"] = "mock"
        self.assertEqual(["claim-evidence-nontarget-kind"], self.check(team_ledger(base, head, [mock])).rule_ids)
        elsewhere = team_ledger(base, head, [claim]); elsewhere["target"]["repository"] = "example-org/another-repo"
        elsewhere["checks"][0]["ran_in"]["repository"] = "example-org/another-repo"
        self.assertEqual(["claim-evidence-repo-mismatch"], self.check(elsewhere).rule_ids)
        wrong_base = team_ledger("f" * 40, head, [claim])
        self.assertEqual(["claim-evidence-base-mismatch"], self.check(wrong_base).rule_ids)

    def test_a_pr_supplied_script_never_backs_a_reproduction(self):
        repo, base, head = self.repo()
        _, _, claim = self.links_claim(repo, base, head)
        claim["reproduction"].update(command_provenance="pr_supplied_script", procedure="sh scripts/check-links.sh (added by the PR)", method="exact_author_command")
        self.assertEqual(["claim-author-script-executed"], self.check(team_ledger(base, head, [claim])).rule_ids)

    # ---- AC8: three-part report, generic repository -----------------------------------------------

    def test_report_parts_are_separable_from_the_ledger(self):
        repo, base, head = self.repo()
        _, _, reproduced = self.links_claim(repo, base, head)
        author = {"id": "C2", "text": "table structure checked", "source": "synthetic PR description", "scope": {"kind": "markdown_tables"},
                  "expected_result": "no malformed table", "reproduction": {"method": "not_attempted"}, "disposition": "UNKNOWN",
                  "reason": "no executor run; only the author's statement exists",
                  "evidence": {"source": "author_reported", "observed_result": "author says tables are fine"}}
        ledger = team_ledger(base, head, [reproduced, author], decisions=["C2: author-reported only, not reproduced"])
        self.assertEqual([], self.check(ledger).rule_ids)
        claims = ledger["validation_claims"]
        independently_reproduced = [c["id"] for c in claims if c["disposition"] in ("REPRODUCED", "FAILED") and c["evidence"]["source"] == "independent_run"]
        author_reported = [c["id"] for c in claims if c["evidence"]["source"] == "author_reported"]
        gaps = [c["id"] for c in claims if c["disposition"] in ("BLOCKED", "UNKNOWN", "EXCLUDED")]
        self.assertEqual((["C1"], ["C2"], ["C2"]), (independently_reproduced, author_reported, gaps))

    def test_renamed_repository_changes_no_verdict(self):
        repo, base, head = self.repo()
        _, _, claim = self.links_claim(repo, base, head)
        ledger = team_ledger(base, head, [claim])
        original = self.check(ledger)
        text = json.dumps(ledger).replace(LABEL, "acme/zeta-widget")
        self.assertEqual(original.rule_ids, checker.check_ledger(json.loads(text)).rule_ids)


if __name__ == "__main__":
    unittest.main()
