"""Round 2 hardening tests for tools/reproduce_claims.py (issue #14): tab indentation, tight
numbered lists, fail-closed vs ordinary PRs, inline boundaries, parse budgets, container-bound
comments, the informational masked counters, and a table-driven regression corpus."""

from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.claims_support import ROOT, SyntheticRepo, run_check
from tests.test_reproduce_claims import RepoTestCase, cats
from tests.test_reproduce_claims_hardening import BROKEN, GOOD, rules, unsupported_reasons
from tools import reproduce_claims as rc

CORPUS = ROOT / "tests/fixtures/md_scan_corpus.v1.json"


class CorpusTests(unittest.TestCase):
    """Expectations were derived offline with markdown-it-py (not a dependency)."""

    def test_corpus_is_large_and_not_vacuous(self):
        corpus = json.loads(CORPUS.read_text(encoding="utf-8"))
        cases = corpus["cases"]
        self.assertGreaterEqual(len(cases), 30)
        self.assertGreater(sum(len(c["links"]) for c in cases), 40)
        self.assertGreater(sum(c["tables"] for c in cases), 8)
        self.assertEqual(len(cases), len({c["name"] for c in cases}))

    def test_links_and_tables_match_the_expectations(self):
        for case in json.loads(CORPUS.read_text(encoding="utf-8"))["cases"]:
            with self.subTest(case["name"]):
                infos = rc.scan_blocks(rc.split_lines(case["markdown"])).infos
                found = sorted(i.dest for i in rc.extract_links(infos) if i.dest is not None)
                self.assertEqual(case["links"], found)
                tally = rc.Tally(rc.TABLE_CATEGORIES, rc.TABLE_VALIDATED, set())
                rc.scan_tables("x.md", infos, tally)
                self.assertEqual(case["tables"], tally.all["table"] + tally.all["unsupported"])


class Round2Base(RepoTestCase):
    def links(self, md, **kw):
        repo, base, head = self.make({"README.md": "# Ok\n"}, {"doc.md": md})
        return run_check(repo, "md-links", base, head)

    def tables(self, md):
        repo, base, head = self.make({"README.md": "base\n"}, {"doc.md": md})
        return run_check(repo, "md-tables", base, head)

    def assertBroken(self, md):
        code, rec = self.links(md)
        self.assertEqual(1, code, rec["observed_result"])
        self.assertEqual(["file_target_missing"], rules(rec))


class TabAndListTests(Round2Base):
    def test_tab_indented_list_content_keeps_its_links(self):
        self.assertBroken(GOOD + "- item\n\n\t[broken](missing.md)\n")
        self.assertBroken(GOOD + "1. item\n\t[broken](missing.md)\n")

    def test_tab_indented_list_table_is_recognised_as_a_list_table(self):
        code, rec = self.tables("1. item\n\t| a | b |\n\t|---|---|\n\t| x |\n\n| a | b |\n|---|---|\n| x |\n")
        self.assertEqual(["list_table"], unsupported_reasons(rec))
        self.assertEqual(["body_row_cell_mismatch"], rules(rec))

    def test_second_and_later_items_of_a_tight_numbered_list_are_items(self):
        self.assertBroken(GOOD + "1. a\n2. b\n\n    [broken](missing.md)\n")
        self.assertBroken(GOOD + "1. Install it\n2. ```sh\n   run\n   ```\n\n[broken](missing.md)\n\n```sh\nz\n```\n")

    def test_table_indented_under_a_later_step_is_a_list_table_not_skipped(self):
        code, rec = self.tables("1. a\n2. b\n\n    | a | b |\n    |---|---|\n    | x |\n\n| a | b |\n|---|---|\n| x |\n")
        self.assertEqual(["body_row_cell_mismatch"], rules(rec))

    def test_nesting_is_capped_and_reported_without_a_blowup(self):
        started = time.monotonic()
        code, rec = self.links("- " * 20000 + "x\n" + GOOD)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(["list_nesting_too_deep"], unsupported_reasons(rec))

    def test_near_cap_inputs_finish_quickly_or_are_reported(self):
        for body in ("[a](" * 70000, "<a " * 95000, "[a](x " * 45000):
            with self.subTest(body=body[:6]):
                started = time.monotonic()
                code, rec = self.links(body + "\n" + GOOD)
                self.assertLess(time.monotonic() - started, 5)
                self.assertNotEqual(2, code)

    def test_link_parse_work_beyond_the_budget_is_reported_unsupported(self):
        code, rec = self.links("[a](" * 70000 + "\n" + GOOD)
        self.assertEqual(["scan_budget_exceeded"], unsupported_reasons(rec))
        self.assertEqual(3, code, "nothing in the oversized file was validated")


class InlineBoundaryTests(Round2Base):
    def test_a_stray_backtick_does_not_pair_across_blocks(self):
        self.assertBroken(GOOD + "- press ` key [broken](missing.md)\n- and ` key\n")
        self.assertBroken(GOOD + "# a ` b\n[broken](missing.md) `\n")
        self.assertBroken("| a | b |\n|---|---|\n| ` | [broken](missing.md) |\n| ` | y |\n" + GOOD)


class ContainerBoundCommentTests(Round2Base):
    def test_a_quote_comment_ends_with_its_quote(self):
        self.assertBroken("> <!-- note\n\n[broken](missing.md)\n\n<!-- end -->\n" + GOOD)

    def test_a_list_html_block_ends_with_its_list(self):
        self.assertBroken("- <pre>\n  x\n\n[broken](missing.md)\n" + GOOD)

    def test_empty_comment_forms_are_not_openers(self):
        self.assertBroken(GOOD + "<!--> x\n" + BROKEN)
        self.assertBroken(GOOD + "text <!---> more\n" + BROKEN)


class FailClosedOrdinaryPrTests(RepoTestCase):
    def test_a_file_that_only_loses_lines_can_gain_a_blank_line_at_eof_without_failing_closed(self):
        repo, base, head = self.make({"a.md": "x\n\ntail\n", "README.md": "x\n"}, {"a.md": "x\n\n", "b.md": "bad   \n"})
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(1, code, rec["observed_result"])
        found = sorted((f["file"], f["detail"]) for f in rec["findings"] if f["severity"] == "defect")
        self.assertEqual([("a.md", "new blank line at EOF"), ("b.md", "trailing whitespace")], found)

    def test_defects_exit_one_even_when_the_added_line_population_is_empty(self):
        repo, base, head = self.make({"a.md": "x\n\ntail\n"}, {"a.md": "x\n\n"})
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(1, code)
        self.assertEqual(0, rec["population"]["count"])
        self.assertEqual(1, rec["defect_count"])

    def test_a_symlink_entry_is_known_but_ignored(self):
        repo = SyntheticRepo()
        self.addCleanup(repo.close)
        base = repo.commit({"README.md": "x\n"})
        repo.add_special_entry("s", "120000", content=b"target.md   ")
        repo.write({"t.md": "ok\n"})
        repo.git("add", "t.md")
        head = repo.commit_staged()
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(0, code, rec["observed_result"])
        self.assertEqual(["symlink_entry"], unsupported_reasons(rec))
        self.assertEqual([], [f for f in rec["findings"] if f["severity"] == "defect"])


class AttributeWarningTests(RepoTestCase):
    def test_a_diff_driver_name_is_not_an_override(self):
        code, rec = self.diff({"README.md": "x\n"}, {"a.md": "ok\n", ".gitattributes": "*.md diff=markdown\n"})
        self.assertEqual([], rec["check_config"]["attribute_overrides"])
        self.assertEqual(0, rec["warning_count"])
        self.assertIn("a.md", rec["population"]["files"])


class MaskedCounterTests(Round2Base):
    def test_masked_link_like_text_is_counted_and_stated_without_changing_the_verdict(self):
        md = (GOOD + "```\n[a](a.md) [b](b.md)\n```\n\n`[c](c.md)`\n\n<!-- [d](d.md) -->\n\n    [e](e.md)\n")
        code, rec = self.links(md)
        self.assertEqual(0, code)
        self.assertEqual(5, rec["check_config"]["masked_link_like"])
        self.assertIn("5 link-like items sit in regions treated as code or comments (informational)", rec["observed_result"])
        self.assertEqual((0, 0), (rec["defect_count"], rec["unsupported_count"]))
        self.assertEqual(1, cats(rec)["file_target"])

    def test_no_note_when_nothing_is_masked(self):
        code, rec = self.links(GOOD)
        self.assertEqual(0, rec["check_config"]["masked_link_like"])
        self.assertNotIn("informational", rec["observed_result"])

    def test_masked_table_like_rows_are_counted_for_md_tables(self):
        md = "| a | b |\n|---|---|\n| 1 | 2 |\n\n```\n| c | d |\n|---|---|\n```\n\n<!--\n| e |\n|---|\n-->\n"
        code, rec = self.tables(md)
        self.assertEqual(0, code)
        self.assertEqual(2, rec["check_config"]["masked_table_like"])
        self.assertIn("2 table delimiter rows sit in regions treated as code or comments (informational)", rec["observed_result"])

    def test_scanner_mistake_would_leave_a_trace(self):
        # an unterminated fence swallows a broken link: the unsupported note AND the masked count both say so
        code, rec = self.links(GOOD + "```\n[hidden](missing.md)\n")
        self.assertEqual(["unterminated_fence"], unsupported_reasons(rec))
        self.assertEqual(1, rec["check_config"]["masked_link_like"])


class DocsTests(unittest.TestCase):
    def test_testing_strategy_documents_new_limits(self):
        text = (ROOT / "docs/wiki-staging/Testing-Strategy.md").read_text(encoding="utf-8")
        for needle in ("a[0][1]", "undefined-reference", "masked_link_like", "list_nesting_too_deep", "scan_budget_exceeded"):
            self.assertIn(needle, text)

    def test_changed_files_docstring_no_longer_claims_no_rename_detection(self):
        from tools import claims_evidence as ce
        self.assertNotIn("without rename detection", ce.Context.changed_files.__doc__)


if __name__ == "__main__":
    unittest.main()
