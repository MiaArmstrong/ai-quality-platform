"""Round 2 hardening tests for tools/reproduce_claims.py (issue #14): tab indentation, tight
numbered lists, fail-closed vs ordinary PRs, inline boundaries, container-bound comments, and a
table-driven regression corpus checked against the CommonMark and GFM rules."""

from __future__ import annotations

import json
import unittest

from tests.claims_support import ROOT, SyntheticRepo, run_check
from tests.test_reproduce_claims import RepoTestCase, cats
from tests.test_reproduce_claims_hardening import BROKEN, GOOD, rules, unsupported_reasons
from tools import claims_markdown as cm

CORPUS = ROOT / "tests/fixtures/md_scan_corpus.v1.json"


class CorpusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser, _ = cm.load_parser()

    """The expectations were first generated with markdown-it-py, so they are not independent
    of it; each case was then reviewed by hand against the CommonMark 0.31 and GFM rules (the
    fixture's description lists what was checked). The tool must still agree with them."""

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
                doc = cm.parse_markdown(self.parser, case["markdown"].encode("utf-8"))
                found = sorted(i.dest for i in doc.links if i.dest is not None)
                self.assertEqual(case["links"], found)
                self.assertEqual(case["tables"], len(doc.tables) + len(doc.html_tables))
                self.assertEqual([], [i for i in doc.links if i.problem], "no case may leave unreported link-like text")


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
        self.assertEqual([], unsupported_reasons(rec))
        self.assertEqual(["body_row_cell_mismatch", "body_row_cell_mismatch"], rules(rec),
                         "the list table and the root table both have a short row")

    def test_second_and_later_items_of_a_tight_numbered_list_are_items(self):
        self.assertBroken(GOOD + "1. a\n2. b\n\n    [broken](missing.md)\n")
        self.assertBroken(GOOD + "1. Install it\n2. ```sh\n   run\n   ```\n\n[broken](missing.md)\n\n```sh\nz\n```\n")

    def test_table_indented_under_a_later_step_is_a_list_table_and_is_checked(self):
        code, rec = self.tables("1. a\n2. b\n\n    | a | b |\n    |---|---|\n    | x |\n\n| a | b |\n|---|---|\n| x |\n")
        self.assertEqual(["body_row_cell_mismatch", "body_row_cell_mismatch"], rules(rec))
        self.assertEqual([6, 10], sorted(f["line"] for f in rec["findings"]))

    def test_nesting_beyond_the_parser_limit_is_reported_not_silent(self):
        code, rec = self.links("> " * 150 + "[hidden](missing.md)\n" + GOOD)
        self.assertEqual(["nesting_limit_reached"], unsupported_reasons(rec))
        code, rec = self.links("- " * 150 + "x\n" + GOOD)
        self.assertEqual(["nesting_limit_reached"], unsupported_reasons(rec))

    def test_moderate_nesting_is_parsed_without_a_note(self):
        self.assertBroken("> " * 20 + "[broken](missing.md)\n" + GOOD)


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


class DocsTests(unittest.TestCase):
    def test_testing_strategy_documents_the_limits(self):
        text = (ROOT / "docs/wiki-staging/Testing-Strategy.md").read_text(encoding="utf-8")
        for needle in ("a[0][1]", "undefined-reference", "markdown-it-py", "nesting_limit_reached",
                       "file_too_large", "200,000", "footnote_continuation_not_scanned", "python -I",
                       "findings_truncated", "no time budget", "table_in_html_block"):
            self.assertIn(needle, text)
        self.assertNotIn("1 MB", text)
        self.assertNotIn("masked_link_like", text)

    def test_changed_files_docstring_no_longer_claims_no_rename_detection(self):
        from tools import claims_evidence as ce
        self.assertNotIn("without rename detection", ce.Context.changed_files.__doc__)


if __name__ == "__main__":
    unittest.main()
