"""Tests for tools/reproduce_claims.py and tools/claims_evidence.py (issue #14, PR 1).

Synthetic git repositories are built in temporary directories (fixed synthetic
authors and dates, isolated git configuration). Tests assert on record contents
and populations, not only on exit codes. Every record is also validated against
.agents/schemas/claim-check-evidence.v1.schema.json and its digest is recomputed.

Missing git FAILS these tests; it is never a skip.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jsonschema import Draft202012Validator

from tests.claims_support import (
    LABEL, ROOT, SCHEMA_PATH, SyntheticRepo, independent_digest, pr_repo, run_check, run_tool,
)
from tools import claims_evidence as ce
from tools import reproduce_claims as rc


class RepoTestCase(unittest.TestCase):
    def make(self, base_files, pr_files):
        repo, base, head = pr_repo(base_files, pr_files)
        self.addCleanup(repo.close)
        return repo, base, head

    def links(self, base_files, pr_files, *extra):
        repo, base, head = self.make(base_files, pr_files)
        return run_check(repo, "md-links", base, head, *extra)

    def tables(self, md: str, *extra):
        repo, base, head = self.make({"README.md": "base\n"}, {"doc.md": md})
        return run_check(repo, "md-tables", base, head, *extra)

    def diff(self, base_files, pr_files, *extra):
        repo, base, head = self.make(base_files, pr_files)
        return run_check(repo, "diff-check", base, head, *extra)


def cats(record):
    return record["population"]["by_category"]


class GitPrerequisiteTests(unittest.TestCase):
    def test_git_is_available_and_modern_enough(self):
        # Missing git must fail here; it is never a skip.
        version = ce.git_version()
        self.assertGreaterEqual(version, ce.MIN_GIT_ATTR_SOURCE, "git >= 2.40 is required for diff-check")


class MdLinksTests(RepoTestCase):
    def test_forty_two_links_positive_population_and_claim_match(self):
        targets = {f"docs/t{i}.md": f"# T{i}\n" for i in range(40)}
        body = "# Index\n\n## Section\n\n" + "".join(f"- [t{i}](docs/t{i}.md)\n" for i in range(40))
        body += "\n[up](#index) and [sec](#section)\n"
        code, rec = self.links({"README.md": "base\n", **targets}, {"index.md": body},
                               "--claimed", "file_target=40", "--claimed", "total=42")
        self.assertEqual(0, code)
        self.assertEqual(40, cats(rec)["file_target"])
        self.assertEqual(2, cats(rec)["anchor"])
        self.assertEqual(42, rec["population"]["count"])
        self.assertEqual(0, rec["defect_count"])
        self.assertTrue(all(c["match"] for c in rec["claimed_comparison"]))
        self.assertIn("index.md", rec["population"]["files"])
        self.assertEqual(["index.md"], rec["population"]["changed_files"])
        self.assertEqual(42, rec["changed_subset"]["count"])

    def test_claimed_forty_two_against_observed_thirty_eight_is_recorded(self):
        targets = {f"t{i}.md": "x\n" for i in range(38)}
        body = "".join(f"[t{i}](t{i}.md)\n" for i in range(38))
        code, rec = self.links({"a.md": "x\n", **targets}, {"index.md": body}, "--claimed", "file_target=42")
        self.assertEqual(0, code)
        self.assertEqual([{"category": "file_target", "claimed": 42, "observed": 38, "match": False}],
                         rec["claimed_comparison"])
        self.assertIn("claimed count differs", rec["observed_result"])

    def test_claimed_total_counts_every_found_link_not_only_validated(self):
        code, rec = self.links({"a.md": "x\n"}, {"i.md": "[a](a.md) [e](https://example.com/x)\n"},
                               "--claimed", "total=2", "--claimed", "validated=1")
        self.assertEqual(0, code)
        self.assertTrue(all(c["match"] for c in rec["claimed_comparison"]), rec["claimed_comparison"])

    def test_broken_file_link_is_a_defect_with_location(self):
        code, rec = self.links({"a.md": "x\n"}, {"i.md": "ok [a](a.md)\n\n[gone](missing.md)\n"})
        self.assertEqual(1, code)
        self.assertEqual(1, rec["defect_count"])
        finding = rec["findings"][0]
        self.assertEqual(("file_target_missing", "i.md", 3, "defect"),
                         (finding["rule"], finding["file"], finding["line"], finding["severity"]))
        self.assertEqual(2, cats(rec)["file_target"], "a broken link is still part of the checked population")

    def test_working_tree_is_never_read(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"i.md": "[gone](missing.md)\n"})
        repo.write({"missing.md": "created only in the working tree\n", "i.md": "[fixed](a.md)\n"})
        code, rec = run_check(repo, "md-links", base, head)
        self.assertEqual(1, code)
        self.assertEqual("file_target_missing", rec["findings"][0]["rule"])

    def test_case_only_mismatch_is_a_warning_not_a_defect(self):
        code, rec = self.links({"Docs/Readme.md": "x\n"}, {"i.md": "[r](docs/readme.md)\n"})
        self.assertEqual(0, code)
        self.assertEqual(0, rec["defect_count"])
        self.assertEqual(1, rec["warning_count"])
        self.assertEqual(1, cats(rec)["case_mismatch"])
        self.assertEqual("case_mismatch", rec["findings"][0]["rule"])

    def test_percent_decoding_query_directory_and_root_relative(self):
        files = {"my docs/a file.md": "x\n", "dir/inner.md": "x\n"}
        body = "[a](my%20docs/a%20file.md?raw=1) [d](dir/) [r](/dir/inner.md) [p](<my docs/a file.md>)\n"
        code, rec = self.links(files, {"i.md": body})
        self.assertEqual(0, code)
        self.assertEqual(4, cats(rec)["file_target"])

    def test_escape_above_repository_root_is_a_defect(self):
        code, rec = self.links({"a.md": "x\n"}, {"sub/i.md": "[x](../../outside.md)\n"})
        self.assertEqual(1, code)
        self.assertEqual("escapes_repository_root", rec["findings"][0]["rule"])

    def test_anchors_use_github_slugs_with_deduplication(self):
        doc = ("# Title\n\n## Setup & Run: v1.2!\n\n## Repeat\n\n## Repeat\n\n## Repeat 1\n\n"
               "## `code` and *emph*\n\n## Link to [text](a.md)\n")
        body = ("[a](#title) [b](#setup--run-v12) [c](#repeat) [d](#repeat-1) [e](#repeat-1-1) "
                "[f](#code-and-emph) [g](#link-to-text) [h](d.md#title)\n")
        code, rec = self.links({"d.md": doc, "a.md": "x\n"}, {"i.md": doc + "\n" + body})
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual(8, cats(rec)["anchor"])

    def test_missing_anchor_is_a_defect_and_case_only_anchor_a_warning(self):
        doc = "# Real Heading\n\n[ok](#real-heading) [bad](#no-such) [case](#Real-Heading)\n"
        code, rec = self.links({"a.md": "x\n"}, {"i.md": doc})
        self.assertEqual(1, code)
        self.assertEqual(["anchor_not_found"], [f["rule"] for f in rec["findings"] if f["severity"] == "defect"])
        self.assertEqual(["case_mismatch"], [f["rule"] for f in rec["findings"] if f["severity"] == "warning"])
        self.assertEqual(2, cats(rec)["anchor"])
        self.assertEqual(1, cats(rec)["case_mismatch"])

    def test_anchor_into_another_file_and_missing_target_file(self):
        code, rec = self.links({"d.md": "# Present\n"}, {"i.md": "[a](d.md#present) [b](d.md#absent) [c](nofile.md#x)\n"})
        self.assertEqual(1, code)
        self.assertEqual(["anchor_not_found", "file_target_missing"], sorted(f["rule"] for f in rec["findings"]))

    def test_images_are_a_separate_category_and_local_images_must_exist(self):
        files = {"img/ok.png": b"\x89PNG", "a.md": "x\n"}
        body = "![ok](img/ok.png) ![gone](img/gone.png) [t](a.md) ![e](https://example.com/p.png)\n"
        code, rec = self.links(files, {"i.md": body})
        self.assertEqual(1, code)
        self.assertEqual(2, cats(rec)["image"])
        self.assertEqual(1, cats(rec)["file_target"])
        self.assertEqual(1, cats(rec)["external_not_fetched"])
        self.assertEqual(["image_target_missing"], [f["rule"] for f in rec["findings"]])

    def test_external_urls_are_counted_but_never_validated(self):
        body = "[x](https://example.com) <https://example.org/a> <mail@example.invalid> [m](mailto:a@example.invalid)\n"
        code, rec = self.links({"a.md": "x\n"}, {"i.md": body + "[local](a.md)\n"})
        self.assertEqual(0, code)
        self.assertEqual(4, cats(rec)["external_not_fetched"])
        self.assertEqual(1, rec["population"]["count"])
        self.assertEqual(5, rec["population"]["total_found"])

    def test_only_external_links_is_an_empty_validated_population(self):
        code, rec = self.links({"a.md": "x\n"}, {"i.md": "[x](https://example.com)\n"})
        self.assertEqual(3, code)
        self.assertEqual(0, rec["population"]["count"])
        self.assertEqual(1, cats(rec)["external_not_fetched"])

    def test_no_markdown_files_and_no_links_are_empty_populations(self):
        code, rec = self.links({"a.txt": "x\n"}, {"b.txt": "y\n"})
        self.assertEqual(3, code)
        self.assertEqual([], rec["population"]["files"])
        code, rec = self.links({"a.md": "x\n"}, {"b.md": "no links here\n"})
        self.assertEqual(3, code)
        self.assertEqual(["a.md", "b.md"], rec["population"]["files"])
        self.assertEqual(0, rec["population"]["count"])

    def test_code_comments_and_indented_code_are_not_parsed(self):
        body = (
            "```\n[fence](nope1.md)\n```\n\n"
            "~~~md\n[tilde](nope2.md)\n~~~\n\n"
            "inline `[span](nope3.md)` and ``[double `tick](nope4.md)`` here\n\n"
            "<!-- [comment](nope5.md) -->\n\n"
            "<!--\n[multi](nope6.md)\n-->\n\n"
            "    [indented](nope7.md)\n\n"
            "- item\n\n    [list continuation is a real link](kept.md)\n\n"
            "[real](a.md)\n"
        )
        code, rec = self.links({"a.md": "x\n", "kept.md": "x\n"}, {"i.md": body})
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual(2, cats(rec)["file_target"])

    def test_reference_links_definitions_and_labels(self):
        body = ("[a][Ref One] [b][] [shortcut] [undefined][nolabel] [not a link]\n\n"
                "[ref   one]: a.md \"Title\"\n[b]: <a.md>\n[shortcut]: missing.md\n[unused]: a.md\n")
        code, rec = self.links({"a.md": "x\n"}, {"i.md": body})
        self.assertEqual(1, code)
        rules = sorted(f["rule"] for f in rec["findings"])
        self.assertEqual(["file_target_missing", "undefined_reference"], rules)
        self.assertEqual(1, cats(rec)["undefined_reference"])
        # a.md x2 (uses), shortcut -> missing, unused definition counted once => 4 file targets
        self.assertEqual(4, cats(rec)["file_target"])

    def test_titles_parentheses_and_balanced_destinations(self):
        files = {"a(1).md": "x\n", "b.md": "x\n"}
        body = "[t](b.md \"a title\") [u](b.md 'x') [v](a(1).md) [w](<a(1).md>)\n"
        code, rec = self.links(files, {"i.md": body})
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual(4, cats(rec)["file_target"])

    def test_unsupported_syntax_is_reported_not_validated(self):
        files = {"html-anchor.md": "<a name=\"custom\"></a>\n\ntext\n", "tool.py": "x\n", "a.md": "x\n"}
        body = ("<a href=\"gone.md\">raw</a> [bad dest](not closed.md) "
                "[line](tool.py#L10) [anchor](html-anchor.md#custom-b)\n[ok](a.md)\n")
        code, rec = self.links(files, {"i.md": body})
        reasons = sorted(u["reason"] for u in rec["unsupported"])
        self.assertIn("html_link", reasons)
        self.assertIn("unparseable_link_destination", reasons)
        self.assertIn("fragment_on_non_markdown_target", reasons)
        self.assertIn("anchor_may_use_unsupported_syntax", reasons)
        self.assertEqual(len(reasons), rec["unsupported_count"])
        self.assertEqual(len(reasons), cats(rec)["unsupported"])
        self.assertNotIn("anchor_not_found", [f["rule"] for f in rec["findings"]])

    def test_setext_headings_provide_anchors(self):
        files = {"setext.md": "Heading Text\n============\n\nSub Heading\n-----------\n"}
        code, rec = self.links(files, {"i.md": "[a](setext.md#heading-text) [b](setext.md#sub-heading) [c](setext.md#nope)\n"})
        self.assertEqual(1, code)
        self.assertEqual(["anchor_not_found"], [f["rule"] for f in rec["findings"]])
        self.assertEqual(3, cats(rec)["anchor"])

    def test_only_unsupported_items_never_become_a_validated_population(self):
        code, rec = self.links({"a.md": "x\n"}, {"i.md": "<a href=\"x.md\">raw</a> <img src=\"y.png\">\n"})
        self.assertEqual(3, code)
        self.assertEqual(0, rec["population"]["count"])
        self.assertEqual(2, rec["unsupported_count"])
        self.assertEqual(2, rec["population"]["total_found"])

    def test_symlink_and_submodule_entries_are_unsupported_for_fragments_and_paths(self):
        repo = SyntheticRepo()
        self.addCleanup(repo.close)
        base = repo.commit({"a.md": "# H\n"})
        repo.write({"i.md": "[s](link.md#h) [m](sub/file.md) [d](sub) [ok](a.md)\n"})
        repo.add_special_entry("link.md", "120000")
        repo.add_special_entry("sub", "160000")
        repo.git("add", "i.md")
        head = repo.commit_staged()
        code, rec = run_check(repo, "md-links", base, head)
        self.assertEqual(0, code, rec["findings"])
        reasons = sorted(u["reason"] for u in rec["unsupported"])
        self.assertEqual(["fragment_on_symlink_or_submodule", "path_through_symlink_or_submodule"], reasons)
        self.assertEqual(2, cats(rec)["file_target"], "plain submodule dir and a.md resolve")

    def test_defects_in_unchanged_files_are_reported_separately_from_changed_subset(self):
        code, rec = self.links({"old.md": "[gone](missing.md)\n", "a.md": "x\n"}, {"new.md": "[ok](a.md)\n"})
        self.assertEqual(1, code)
        self.assertEqual(1, rec["defect_count"])
        self.assertFalse(rec["findings"][0]["changed_file"])
        self.assertEqual(["new.md"], rec["changed_subset"]["files"])
        self.assertEqual(0, rec["changed_subset"]["defect_count"])
        self.assertEqual(1, rec["changed_subset"]["count"])
        self.assertEqual(2, rec["population"]["count"])

    def test_paths_option_restricts_the_population(self):
        files = {"docs/a.md": "[x](gone.md)\n", "b.md": "[y](c.md)\n", "c.md": "x\n"}
        code, rec = self.links({"seed.md": "x\n"}, files, "--paths", "b.md")
        self.assertEqual(0, code)
        self.assertEqual(["b.md"], rec["population"]["files"])

    def test_footnotes_task_lists_and_escaped_brackets_are_not_links(self):
        body = "text[^1] \\[x](nope.md) - [ ] todo - [x] done\n\n[^1]: note\n[kept](a.md)\n"
        code, rec = self.links({"a.md": "x\n"}, {"i.md": body})
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual(1, cats(rec)["file_target"])

    def test_nested_image_inside_link_counts_both(self):
        code, rec = self.links({"a.md": "x\n", "p.png": b"x"}, {"i.md": "[![alt](p.png)](a.md)\n"})
        self.assertEqual(0, code)
        self.assertEqual(1, cats(rec)["image"])
        self.assertEqual(1, cats(rec)["file_target"])


class MdTablesTests(RepoTestCase):
    GOOD = "| a | b |\n|---|:-:|\n| 1 | 2 |\n| 3 | 4 |\n"

    def test_well_formed_tables_are_counted(self):
        code, rec = self.tables(self.GOOD + "\ntext\n\n" + "x | y\n--|--\n1 | 2\n")
        self.assertEqual(0, code)
        self.assertEqual(2, cats(rec)["table"])
        self.assertEqual(2, rec["population"]["count"])
        self.assertEqual(["README.md", "doc.md"], sorted(rec["population"]["files"], key=lambda f: f != "README.md"))
        self.assertEqual(2, rec["changed_subset"]["count"])

    def test_header_delimiter_mismatch_is_labelled_not_a_table(self):
        code, rec = self.tables("| a | b |\n|---|\n| 1 | 2 |\n")
        self.assertEqual(1, code)
        finding = rec["findings"][0]
        self.assertEqual("header_delimiter_mismatch", finding["rule"])
        self.assertIn("not a table in GFM", finding["detail"])
        self.assertEqual(1, cats(rec)["not_a_table"])
        self.assertEqual(0, cats(rec)["table"])

    def test_body_rows_with_too_few_or_too_many_cells_are_flagged(self):
        code, rec = self.tables("| a | b |\n|---|---|\n| 1 |\n| 1 | 2 | 3 |\n| ok | ok |\n")
        self.assertEqual(1, code)
        self.assertEqual([("body_row_cell_mismatch", 3), ("body_row_cell_mismatch", 4)],
                         [(f["rule"], f["line"]) for f in rec["findings"]])

    def test_escaped_pipe_is_one_cell_but_pipe_in_code_span_splits(self):
        code, rec = self.tables("| a | b |\n|---|---|\n| x \\| y | z |\n")
        self.assertEqual(0, code)
        code, rec = self.tables("| a | b |\n|---|---|\n| `x | y` | z |\n")
        self.assertEqual(1, code)
        self.assertEqual("body_row_cell_mismatch", rec["findings"][0]["rule"])

    def test_pipes_without_a_delimiter_row_are_not_flagged_and_not_counted(self):
        code, rec = self.tables("one | two | three\nfour | five\n")
        self.assertEqual(3, code, "no table exists, so the population is empty")
        self.assertEqual([], rec["findings"])

    def test_zero_tables_is_an_empty_population(self):
        code, rec = self.tables("just prose\n")
        self.assertEqual(3, code)
        self.assertEqual(0, rec["population"]["count"])

    def test_table_ends_at_blank_line_and_heading(self):
        code, rec = self.tables("| a |\n|---|\n| 1 |\n\nfree text | with pipes | here\n\n| c |\n|---|\n| 2 |\n# H\n")
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual(2, cats(rec)["table"])

    def test_tables_in_code_fences_are_ignored(self):
        code, rec = self.tables("```\n| a | b |\n|---|\n```\n\n" + self.GOOD)
        self.assertEqual(0, code)
        self.assertEqual(1, cats(rec)["table"])

    def test_blockquote_and_list_tables_are_checked_and_html_tables_are_unsupported(self):
        md = ("> | a |\n> |---|\n> | 1 |\n\n- item\n\n  | a |\n  |---|\n  | 1 |\n\n<table><tr><td>x</td></tr></table>\n")
        code, rec = self.tables(md)
        self.assertEqual(0, code)
        self.assertEqual(["html_table"], sorted(u["reason"] for u in rec["unsupported"]))
        self.assertEqual(2, rec["population"]["count"], "the quote table and the list table are real GFM tables")
        self.assertEqual(3, cats(rec)["table"] + cats(rec)["unsupported"])

    def test_html_tables_alone_are_not_a_validated_population(self):
        code, rec = self.tables("<table><tr><td>x</td></tr></table>\n")
        self.assertEqual(3, code)
        self.assertEqual(["html_table"], sorted(u["reason"] for u in rec["unsupported"]))
        self.assertEqual(0, rec["population"]["count"])

    def test_defects_in_quote_and_list_tables_are_found(self):
        md = "> | a | b |\n> |---|---|\n> | 1 |\n\n- item\n\n  | a | b |\n  |---|---|\n  | 1 | 2 | 3 |\n"
        code, rec = self.tables(md)
        self.assertEqual(1, code)
        self.assertEqual([("body_row_cell_mismatch", 3), ("body_row_cell_mismatch", 9)],
                         [(f["rule"], f["line"]) for f in rec["findings"]])

    def test_defects_in_unchanged_files_are_not_in_changed_subset(self):
        repo, base, head = self.make({"old.md": "| a | b |\n|---|\n"}, {"new.md": self.GOOD})
        code, rec = run_check(repo, "md-tables", base, head)
        self.assertEqual(1, code)
        self.assertEqual(0, rec["changed_subset"]["defect_count"])
        self.assertEqual(1, rec["defect_count"])


class DiffCheckTests(RepoTestCase):
    def test_whitespace_added_in_the_pr_is_found_with_a_clean_working_tree(self):
        repo, base, head = self.make({"a.md": "clean\n"}, {"b.md": "bad line   \nspace before tab \t\nok\n"})
        self.assertEqual("", repo.git("status", "--porcelain"), "precondition: the working tree is clean")
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(1, code)
        self.assertEqual([("b.md", 1, "trailing whitespace"), ("b.md", 2, "trailing whitespace")],
                         sorted((f["file"], f["line"], f["detail"]) for f in rec["findings"]))
        self.assertEqual(3, rec["population"]["count"])
        self.assertEqual(["b.md"], rec["population"]["files"])
        self.assertEqual(rec["ran_in"]["merge_base"], base)

    def test_space_before_tab_and_blank_line_at_eof_are_detected(self):
        code, rec = self.diff({"a.md": "x\n"}, {"b.md": "x\n \tindented\n\n"})
        self.assertEqual(1, code)
        details = sorted(f["detail"] for f in rec["findings"])
        self.assertIn("space before tab in indent", details)
        self.assertIn("new blank line at EOF", details)

    def test_clean_pr_exits_zero_with_added_line_population(self):
        code, rec = self.diff({"a.md": "x\n"}, {"b.md": "one\ntwo\nthree\n"})
        self.assertEqual(0, code)
        self.assertEqual({"added_line": 3, "file": 1, "unsupported": 0}, cats(rec))
        self.assertEqual([], rec["findings"])

    def test_preexisting_whitespace_in_base_is_not_a_pr_defect(self):
        code, rec = self.diff({"old.md": "old   \n"}, {"new.md": "fine\n"})
        self.assertEqual(0, code)

    def test_untracked_worktree_gitattributes_cannot_hide_a_defect(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"b.md": "bad   \n"})
        repo.write({".gitattributes": "* whitespace=-blank-at-eol,-trailing-space\n"})
        self.assertIn("?? .gitattributes", repo.git("status", "--porcelain"))
        # Sanity: without the tool's protections git itself WOULD be fooled by that file.
        hidden = subprocess.run(
            ["git", "diff", "--check", "--no-color", f"{base}...{head}"], cwd=repo.path, env=repo.env,
            capture_output=True, shell=False)
        self.assertEqual(0, hidden.returncode, "precondition: the untracked attribute file hides the defect from plain git")
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(1, code)
        self.assertEqual("trailing whitespace", rec["findings"][0]["detail"])

    def test_local_core_whitespace_config_cannot_hide_a_defect(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"b.md": "bad   \n"})
        repo.git("config", "core.whitespace", "-blank-at-eol,-space-before-tab,-blank-at-eof")
        hidden = subprocess.run(
            ["git", "diff", "--check", "--no-color", f"{base}...{head}"], cwd=repo.path, env=repo.env,
            capture_output=True, shell=False)
        self.assertEqual(0, hidden.returncode, "precondition: local config hides the defect from plain git")
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(1, code)
        self.assertEqual(1, rec["defect_count"])
        self.assertEqual(ce.PINNED_WHITESPACE, rec["check_config"]["core_whitespace"])

    def test_global_git_config_cannot_hide_a_defect(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"b.md": "bad   \n"})
        glob = repo.home / "gitconfig"
        glob.write_text("[core]\n\twhitespace = -blank-at-eol\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(glob)}):
            code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(1, code, "global config must not hide the defect")

    def test_info_attributes_would_hide_a_defect_so_the_run_is_blocked_not_green(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"b.md": "bad   \n"})
        info = repo.path / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("* whitespace=-trailing-space\n", encoding="utf-8")
        hidden = subprocess.run(
            ["git", "--attr-source=" + head, "diff", "--check", "--no-color", f"{base}...{head}"],
            cwd=repo.path, env=repo.env, capture_output=True, shell=False)
        self.assertEqual(0, hidden.returncode, "precondition: even --attr-source cannot bypass info/attributes")
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(2, code)
        self.assertEqual("local_attributes_present", rec["missing_prerequisite"])
        (info / "attributes").write_text("# only a comment\n\n", encoding="utf-8")
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(1, code, "an empty or comment-only info/attributes does not block")

    def test_head_committed_gitattributes_are_applied_and_recorded(self):
        files = {".gitattributes": "*.md whitespace=-trailing-space,-blank-at-eol\n", "b.md": "bad   \n"}
        code, rec = self.diff({"a.md": "x\n"}, files)
        self.assertEqual(0, code)
        self.assertEqual([".gitattributes"], rec["check_config"]["head_gitattributes_with_whitespace"])
        self.assertEqual("head_tree", rec["check_config"]["attributes_source"])

    def test_empty_deletion_only_and_binary_only_diffs_are_empty_populations(self):
        repo, base, head = self.make({"a.md": "one\ntwo\n"}, {"a.md": None})
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(3, code, "deletion-only diff")
        self.assertEqual(0, rec["population"]["count"])
        code, rec = run_check(repo, "diff-check", head, head)
        self.assertEqual(3, code, "empty diff")
        repo2, base2, head2 = self.make({"a.md": "x\n"}, {"img.bin": b"\x00\x01\x02binary\x00"})
        code, rec = run_check(repo2, "diff-check", base2, head2)
        self.assertEqual(3, code, "binary-only diff")
        self.assertEqual(["binary_file"], [u["reason"] for u in rec["unsupported"]])
        self.assertEqual(0, rec["population"]["count"])

    def test_binary_files_alongside_text_are_reported_unsupported(self):
        code, rec = self.diff({"a.md": "x\n"}, {"img.bin": b"\x00\x01\x02", "t.md": "text\n"})
        self.assertEqual(0, code)
        self.assertEqual(1, rec["population"]["count"])
        self.assertEqual(["img.bin"], [u["file"] for u in rec["unsupported"]])

    def test_git_older_than_attr_source_support_is_a_prerequisite_failure(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"b.md": "y\n"})
        with mock.patch.object(ce, "git_version", return_value=(2, 39, 9)):
            code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(2, code)
        self.assertEqual("git_too_old", rec["missing_prerequisite"])


class PrerequisiteTests(RepoTestCase):
    def assertPrereq(self, code, rec, expected):
        self.assertEqual(2, code)
        self.assertEqual(expected, rec["missing_prerequisite"])
        self.assertIsNone(rec["population"])
        self.assertIn(expected, rec["observed_result"])

    def test_unresolved_revision(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"b.md": "y\n"})
        code, rec = run_check(repo, "md-links", "0" * 40, head)
        self.assertPrereq(code, rec, "unresolved_revision")
        self.assertIsNone(rec["ran_in"]["base_revision"])
        code, rec = run_check(repo, "md-links", base, "no-such-branch")
        self.assertPrereq(code, rec, "unresolved_revision")
        self.assertEqual(base, rec["ran_in"]["base_revision"], "what was resolved is kept")

    def test_option_looking_revision_is_rejected_not_passed_to_git(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"b.md": "y\n"})
        code, out, _ = run_tool(["diff-check", "--repository", LABEL, "--base=--output=owned.txt",
                                 "--head", head, "--repo", str(repo.path), "--json"])
        rec = json.loads(out)
        self.assertPrereq(code, rec, "unresolved_revision")
        self.assertFalse((repo.path / "owned.txt").exists())

    def test_no_merge_base(self):
        repo = SyntheticRepo()
        self.addCleanup(repo.close)
        a = repo.commit({"a.md": "x\n"})
        repo.git("checkout", "-q", "--orphan", "other")
        b = repo.commit({"b.md": "y\n"})
        code, rec = run_check(repo, "md-links", a, b)
        self.assertPrereq(code, rec, "no_merge_base")
        self.assertEqual(b, rec["ran_in"]["head_revision"])

    def test_shallow_clone(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"b.md": "y\n"})
        clone = repo.path.parent / "shallow"
        repo.git("clone", "-q", "--depth", "1", "file://" + repo.path.as_posix(), str(clone), cwd=repo.path.parent)
        self.assertEqual("true", repo.git("rev-parse", "--is-shallow-repository", cwd=clone))
        out = run_tool(["md-links", "--repository", LABEL, "--base", "HEAD", "--head", "HEAD", "--repo", str(clone), "--json"])
        rec = json.loads(out[1])
        self.assertEqual(2, out[0])
        self.assertEqual("shallow_clone", rec["missing_prerequisite"])

    def test_not_a_git_repository(self):
        with tempfile.TemporaryDirectory(prefix="claims-test-") as tmp:
            code, out, _ = run_tool(["md-links", "--repository", LABEL, "--base", "a", "--head", "b", "--repo", tmp, "--json"])
        rec = json.loads(out)
        self.assertEqual(2, code)
        self.assertEqual("not_a_git_repository", rec["missing_prerequisite"])

    def test_git_binary_missing_is_reported_not_skipped(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"b.md": "y\n"})
        with mock.patch("tools.claims_evidence.subprocess.run", side_effect=FileNotFoundError):
            code, rec = run_check(repo, "md-links", base, head)
        self.assertPrereq(code, rec, "git_not_found")

    def test_unexpected_error_becomes_a_coded_record_without_traceback(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"b.md": "y\n"})
        with mock.patch.dict(rc.RUNNERS, {"md-links": mock.Mock(side_effect=RuntimeError("secret detail"))}):
            code, rec = run_check(repo, "md-links", base, head)
        self.assertPrereq(code, rec, "internal_error")
        self.assertNotIn("secret detail", json.dumps(rec))

    def test_repository_label_must_be_a_label_not_a_path(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"b.md": "y\n"})
        for bad in ("/abs/path", "C:/Users/x/repo", "..", "a/../b", "has space", "back\\slash", ""):
            with self.subTest(label=bad), self.assertRaises(SystemExit) as cm:
                run_tool(["md-links", "--repository", bad, "--base", base, "--head", head, "--repo", str(repo.path)])
            self.assertEqual(2, cm.exception.code)

    def test_records_never_contain_local_paths_or_raw_stderr(self):
        repo, base, head = self.make({"a.md": "[x](gone.md)\n"}, {"b.md": "bad   \n"})
        text = ""
        for command in ("md-links", "md-tables", "diff-check"):
            _, rec = run_check(repo, command, base, head)
            text += json.dumps(rec)
        _, rec = run_check(repo, "md-links", "0" * 40, head)
        text += json.dumps(rec)
        for needle in (str(repo.path), repo.path.as_posix(), str(repo.home), "fatal:", "Traceback", "error:"):
            self.assertNotIn(needle, text)
        self.assertIn(LABEL, text)


class RecordTests(RepoTestCase):
    def test_tools_do_not_write_anything(self):
        repo, base, head = self.make({"a.md": "[x](b.md)\n| a |\n|---|\n"}, {"b.md": "bad   \n"})
        before = repo.snapshot()
        for command in ("md-links", "md-tables", "diff-check"):
            run_check(repo, command, base, head)
        self.assertEqual(before, repo.snapshot(), "no file or .git entry may change")

    def test_records_pin_full_shas_and_digest_is_canonical(self):
        repo, base, head = self.make({"a.md": "[x](a.md)\n"}, {"b.md": "[y](a.md)\n"})
        code, rec = run_check(repo, "md-links", base, head)
        for key, expected in (("base_revision", base), ("head_revision", head), ("merge_base", base)):
            self.assertEqual(expected, rec["ran_in"][key])
            self.assertRegex(rec["ran_in"][key], r"^[0-9a-f]{40}$")
        self.assertEqual(LABEL, rec["ran_in"]["repository"])
        self.assertEqual(rec["record_sha256"], independent_digest(rec))
        tampered = dict(rec, defect_count=99)
        self.assertNotEqual(rec["record_sha256"], independent_digest(tampered))

    def test_abbreviated_and_symbolic_revisions_are_resolved_to_full_shas(self):
        repo, base, head = self.make({"a.md": "[x](a.md)\n"}, {"b.md": "[y](a.md)\n"})
        code, rec = run_check(repo, "md-links", base[:10], "HEAD")
        self.assertEqual((base, head), (rec["ran_in"]["base_revision"], rec["ran_in"]["head_revision"]))

    def test_mapping_fields_exist_in_every_record_and_in_the_schema(self):
        repo, base, head = self.make({"a.md": "[x](a.md)\n| a |\n|---|\n"}, {"b.md": "[y](a.md)\n"})
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        mapped = ("tool", "tool_versions", "exit_status", "observed_result", "ran_in", "population",
                  "defect_count", "unsupported_count", "record_sha256", "claimed_comparison", "changed_subset", "check_config")
        for command in ("md-links", "md-tables", "diff-check"):
            _, rec = run_check(repo, command, base, head)
            for name in mapped:
                self.assertIn(name, rec)
                self.assertIn(name, schema["properties"])
                self.assertIn(name, schema["description"], f"mapping for {name} must be documented in the schema")
                self.assertIn(name, rc.__doc__, f"mapping for {name} must be documented in the tool docstring")
            self.assertIn("count", rec["population"])
            self.assertIn("unit", rec["population"])
            self.assertIn("files", rec["population"])

    def test_text_output_is_readable_and_exit_code_matches(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"i.md": "[gone](missing.md)\n"})
        code, out, _ = run_tool(["md-links", "--repository", LABEL, "--base", base, "--head", head, "--repo", str(repo.path)])
        self.assertEqual(1, code)
        self.assertIn("file_target_missing i.md:1", out)
        self.assertTrue(out.startswith("md-links: exit 1:"))

    def test_script_entry_point_returns_the_process_exit_code(self):
        repo, base, head = self.make({"a.md": "x\n"}, {"i.md": "[gone](missing.md)\n"})
        proc = subprocess.run(
            [sys.executable, "-I", str(ROOT / "tools/reproduce_claims.py"), "md-links", "--repository", LABEL,
             "--base", base, "--head", head, "--repo", str(repo.path), "--json"],
            capture_output=True, cwd=repo.path.parent, shell=False)
        self.assertEqual(1, proc.returncode, proc.stderr.decode("utf-8", "replace"))
        self.assertEqual(1, json.loads(proc.stdout)["defect_count"])

    def test_usage_errors_exit_2(self):
        for argv in ([], ["md-links"], ["md-links", "--repository", LABEL, "--base", "a"],
                     ["md-links", "--repository", LABEL, "--base", "a", "--head", "b", "--claimed", "x"],
                     ["bogus", "--repository", LABEL, "--base", "a", "--head", "b"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as cm:
                run_tool(argv)
            self.assertEqual(2, cm.exception.code)


class SchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        cls.validator = Draft202012Validator(cls.schema)

    def good_record(self):
        repo, base, head = pr_repo({"a.md": "[x](a.md)\n"}, {"b.md": "[y](a.md)\n"})
        try:
            return run_check(repo, "md-links", base, head)[1]
        finally:
            repo.close()

    def errors(self, doc):
        return list(self.validator.iter_errors(doc))

    def test_schema_is_valid_and_registered(self):
        Draft202012Validator.check_schema(self.schema)
        from tools.validate_contracts import load_yaml
        registry = load_yaml(ROOT / ".agents/agent-registry.yaml")
        self.assertEqual(".agents/schemas/claim-check-evidence.v1.schema.json",
                         registry["schemas"].get("claim_check_evidence"))

    def test_schema_rejects_malformed_records(self):
        good = self.good_record()
        self.assertEqual([], self.errors(good))
        for label, mutate in (
            ("short sha", lambda d: d["ran_in"].update(head_revision="abc123")),
            ("null head with exit 0", lambda d: d["ran_in"].update(head_revision=None)),
            ("missing population with exit 0", lambda d: d.update(population=None)),
            ("exit 2 without code", lambda d: d.update(exit_status=2, missing_prerequisite=None)),
            ("unknown code", lambda d: d.update(exit_status=2, missing_prerequisite="because")),
            ("bad exit status", lambda d: d.update(exit_status=4)),
            ("bad hash", lambda d: d.update(record_sha256="xyz")),
            ("missing field", lambda d: d.pop("observed_result")),
            ("extra field", lambda d: d.update(extra=1)),
            ("wrong version", lambda d: d.update(schema_version="claim-check-evidence/v2")),
            ("bad severity", lambda d: d["findings"].append({"rule": "r", "severity": "info", "file": "f", "line": 1, "category": "c", "detail": "d", "changed_file": True})),
        ):
            with self.subTest(label):
                doc = json.loads(json.dumps(good))
                mutate(doc)
                self.assertTrue(self.errors(doc), f"schema accepted: {label}")


if __name__ == "__main__":
    unittest.main()
