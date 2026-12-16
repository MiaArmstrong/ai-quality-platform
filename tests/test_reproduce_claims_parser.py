"""Parser-backed Markdown behaviour of tools/reproduce_claims.py (issue #14, PR 1).

md-links and md-tables take links, images, headings, tables and code from markdown-it-py's
tokens. These tests cover what the parser does not report by itself (undefined references,
dropped table cells, raw HTML, constructs it swallows), the missing-parser prerequisite, the
import-isolation rule, and hostile input near the file-size cap. They assert on the reported
result, never on wall-clock time; the only time bound is one generous hang guard.
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from unittest import mock

from jsonschema import Draft202012Validator

from tests.claims_support import LABEL, ROOT, SCHEMA_PATH, SyntheticRepo, pr_repo, run_check, run_tool
from tests.test_reproduce_claims import RepoTestCase, cats
from tests.test_reproduce_claims_hardening import BROKEN, GOOD, rules, unsupported_reasons
from tools import claims_markdown as cm

HANG_GUARD_SECONDS = 120  # the single time bound in this module: only a hang, never a speed check


def lines_of(rec, severity="defect"):
    return sorted((f["rule"], f["line"]) for f in rec["findings"] if f["severity"] == severity)


class ParserCase(RepoTestCase):
    def links(self, md, files=None):  # noqa: D102 - one document, one run
        repo, base, head = self.make({"README.md": "# Ok\n", **(files or {})}, {"doc.md": md})
        return run_check(repo, "md-links", base, head)

    def tables(self, md):
        repo, base, head = self.make({"README.md": "base\n"}, {"doc.md": md})
        return run_check(repo, "md-tables", base, head)


class WrappedLinkTests(ParserCase):
    """The reviewer-reported misses: link text wrapped over two lines next to a pipe or a quote."""

    def test_wrapped_link_text_after_inline_code_with_a_pipe_is_found(self):
        code, rec = self.links("Run `ps | grep x`, then read the [installation\nguide](missing.md).\n")
        self.assertEqual(1, code)
        self.assertEqual([("file_target_missing", 1)], lines_of(rec))

    def test_wrapped_link_text_in_a_blockquote_with_lazy_continuation_is_found(self):
        code, rec = self.links("> See the [long\nguide](missing.md).\n")
        self.assertEqual(1, code)
        self.assertEqual([("file_target_missing", 1)], lines_of(rec))

    def test_wrapped_link_line_is_the_line_it_starts_on(self):
        code, rec = self.links("intro\n\nline one\nsecond [wrapped\nover\nthree](missing.md) tail\n")
        self.assertEqual([("file_target_missing", 4)], lines_of(rec))

    def test_wrapped_link_in_list_item_and_next_to_a_pipe_line(self):
        code, rec = self.links("- See the [long\n  guide](missing.md).\n\nUse a|b syntax as in the [long\nguide](missing2.md).\n")
        self.assertEqual([("file_target_missing", 1), ("file_target_missing", 4)], lines_of(rec))


class ReferenceTests(ParserCase):
    def test_undefined_full_collapsed_and_image_references_are_defects(self):
        md = "[a][nope] and [b][] and ![c][gone]\n\n[other]: README.md\n"
        code, rec = self.links(md)
        self.assertEqual(1, code)
        self.assertEqual([("undefined_reference", 1)] * 3, lines_of(rec))
        self.assertEqual(3, cats(rec)["undefined_reference"])

    def test_undefined_reference_in_a_file_without_any_definition(self):
        code, rec = self.links(GOOD + "[x][ref]\n")
        self.assertEqual([("undefined_reference", 3)], lines_of(rec))

    def test_labels_match_case_insensitively_with_collapsed_whitespace(self):
        code, rec = self.links("[a][Ref   One] [b][REF one]\n\n[ref one]: README.md\n")
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual(2, cats(rec)["file_target"])

    def test_reference_inside_code_or_escaped_is_not_a_link(self):
        code, rec = self.links(GOOD + "`[x][ref]` and \\[y\\]\\[ref\\]\n\n```\n[z][ref]\n```\n")
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual([], unsupported_reasons(rec))

    def test_label_with_markup_is_unsupported_not_silent(self):
        code, rec = self.links(GOOD + "[x][*r*]\n")
        self.assertEqual(["reference_label_not_checked"], unsupported_reasons(rec))

    def test_a_defined_label_is_never_reported_as_undefined(self):
        # CommonMark resolves the shortcut `[r]` here; the leftover text must not become a defect
        code, rec = self.links("[a [b](README.md)][r]\n\n[r]: README.md\n")
        self.assertEqual([], lines_of(rec))
        # and the extractor's defensive branch: a leftover `[x][r]` whose label IS defined is unsupported
        parser, _ = cm.load_parser()
        extractor = cm._Extractor(parser, "")
        extractor.refs = {"R": {"href": "README.md"}}
        extractor.leftovers("[x][r] [y][missing]", 1)
        self.assertEqual([("reference_not_resolved", ""), ("undefined_reference", "")],
                         [(i.problem, "") for i in extractor.doc.links])

    def test_nested_link_text_that_defeats_the_outer_link_is_reported(self):
        code, rec = self.links(GOOD + "[outer [x][r]](missing.md)\n\n[r]: README.md\n")
        self.assertEqual(["unparseable_link_destination"], unsupported_reasons(rec))

    def test_footnote_labels_are_not_links_and_not_definitions(self):
        code, rec = self.links(GOOD + "Claim[^1].\n\n[^1]: note\n")
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual(1, cats(rec)["file_target"])
        self.assertEqual([], unsupported_reasons(rec))

    def test_used_definition_counts_at_each_use_and_unused_once(self):
        code, rec = self.links("[a][r] [b][r]\n\n[r]: README.md\n[u]: README.md\n")
        self.assertEqual(3, cats(rec)["file_target"])


class FailedSyntaxTests(ParserCase):
    def test_inline_link_with_a_space_in_the_destination_is_unsupported(self):
        code, rec = self.links(GOOD + "[x](my file.md)\n")
        self.assertEqual(["unparseable_link_destination"], unsupported_reasons(rec))
        self.assertEqual(1, cats(rec)["file_target"], "the rejected link is not counted as validated")

    def test_definition_the_parser_kept_as_text_is_unsupported(self):
        code, rec = self.links(GOOD + "[x]: my file.md\n")
        self.assertEqual(["unparsed_reference_definition"], unsupported_reasons(rec))

    def test_escaped_open_bracket_is_plain_text(self):
        code, rec = self.links(GOOD + "\\[a](a.md) and \\[b\\](c.md)\n")
        self.assertEqual([], unsupported_reasons(rec))
        self.assertEqual(0, code)

    def test_footnote_continuation_paragraph_is_reported_not_silently_skipped(self):
        md = GOOD + "Text[^n].\n\n[^n]: First line\n\n    Continued [link](missing.md).\n"
        code, rec = self.links(md)
        self.assertEqual(["footnote_continuation_not_scanned"], unsupported_reasons(rec))
        self.assertEqual(7, rec["unsupported"][0]["line"])

    def test_indented_code_with_brackets_is_silent_when_the_file_has_no_footnotes(self):
        code, rec = self.links(GOOD + "para\n\n    [x](missing.md)\n")
        self.assertEqual([], unsupported_reasons(rec))
        self.assertEqual(0, code)

    def test_unterminated_fence_and_comment_are_reported(self):
        code, rec = self.links(GOOD + "```\n[hidden](missing.md)\n")
        self.assertEqual(["unterminated_fence"], unsupported_reasons(rec))
        code, rec = self.links(GOOD + "<!--\n[hidden](missing.md)\n")
        self.assertEqual(["unterminated_html_comment"], unsupported_reasons(rec))

    def test_closed_fences_in_containers_are_not_reported(self):
        code, rec = self.links(GOOD + "- ```\n  x\n  ```\n\n> ```\n> y\n> ```\n\n````\n```\n````\n")
        self.assertEqual([], unsupported_reasons(rec))


class HtmlTests(ParserCase):
    def test_external_html_links_and_images_are_counted_relative_ones_are_unsupported(self):
        md = (GOOD + '<a href="https://example.invalid/x"><img src="https://example.invalid/i.png"></a> '
              '<a href="docs/gone.md">raw</a>\n')
        code, rec = self.links(md)
        self.assertEqual(["html_link"], unsupported_reasons(rec))
        self.assertEqual(2, cats(rec)["external_not_fetched"])
        self.assertEqual(0, rec["defect_count"])

    def test_html_block_links_are_found_by_attribute(self):
        md = GOOD + '<p align="center">\n  <img src="img/logo.png">\n</p>\n'
        code, rec = self.links(md)
        self.assertEqual(["html_link"], unsupported_reasons(rec))
        self.assertEqual(4, rec["unsupported"][0]["line"])

    def test_markdown_syntax_inside_an_html_block_is_reported(self):
        md = GOOD + "<details>\n<summary>More</summary>\n[a](missing.md)\n</details>\n"
        code, rec = self.links(md)
        self.assertEqual(["link_text_in_html_block"], unsupported_reasons(rec))

    def test_details_with_blank_lines_keeps_markdown_links(self):
        md = GOOD + "<details>\n<summary>More</summary>\n\n[a](missing.md)\n\n</details>\n"
        code, rec = self.links(md)
        self.assertEqual([("file_target_missing", 6)], lines_of(rec))

    def test_html_in_comments_and_code_is_ignored(self):
        md = GOOD + '<!-- <a href="docs/x.md">c</a> -->\n\n`<a href="docs/y.md">c</a>`\n\n    <img src="docs/z.png">\n'
        code, rec = self.links(md)
        self.assertEqual([], unsupported_reasons(rec))

    def test_html_anchor_makes_a_missing_anchor_unsupported(self):
        code, rec = self.links(GOOD + "[a](other.md#nope)\n", files={"other.md": '<a id="x"></a>\n# T\n'})
        self.assertEqual(["anchor_may_use_unsupported_syntax"], unsupported_reasons(rec))
        self.assertEqual([], lines_of(rec))


class TableTests(ParserCase):
    def test_header_whose_code_span_pipe_splits_is_not_a_gfm_table(self):
        code, rec = self.tables("| a | `b | c` |\n|---|---|\n| 1 | 2 |\n")
        self.assertEqual(1, code)
        self.assertEqual([("header_delimiter_mismatch", 1)], lines_of(rec))
        self.assertEqual(1, cats(rec)["not_a_table"])
        self.assertEqual(0, cats(rec)["table"])

    def test_extra_body_cells_the_parser_drops_are_still_a_defect(self):
        code, rec = self.tables("| a | b |\n|---|---|\n| 1 | 2 | 3 |\n")
        self.assertEqual([("body_row_cell_mismatch", 3)], lines_of(rec))

    def test_header_delimiter_mismatch_in_a_quote_and_list_is_found(self):
        code, rec = self.tables("> | a | b |\n> |---|\n> | 1 | 2 |\n\n- x\n\n  | a |\n  |---|---|\n  | 1 |\n")
        self.assertEqual([("header_delimiter_mismatch", 1), ("header_delimiter_mismatch", 7)], lines_of(rec))

    def test_table_in_a_details_block_after_a_blank_line_is_checked(self):
        code, rec = self.tables("<details>\n<summary>x</summary>\n\n| a | b |\n|---|---|\n| 1 |\n\n</details>\n")
        self.assertEqual([("body_row_cell_mismatch", 6)], lines_of(rec))

    def test_tables_without_outer_pipes_are_recounted(self):
        code, rec = self.tables("a | b\n--- | ---\n1 | 2 | 3\nx | y\n")
        self.assertEqual([("body_row_cell_mismatch", 3)], lines_of(rec))


class FootnoteDefinitionTests(ParserCase):
    """CommonMark reads `[^1]: text` as a link reference definition; GitHub renders it as a footnote
    whose content has working links, so the tool must check those links."""

    def test_links_in_footnote_definitions_are_checked(self):
        for name, body in {
            "plain": "[^1]: [RFC](missing.md)\n",
            "trailing period": "[^1]: [RFC](missing.md).\n",
            "image": "[^1]: ![shot](missing.png)\n",
            "next indented line": "[^1]:\n    [RFC](missing.md)\n",
        }.items():
            with self.subTest(name):
                code, rec = self.links(GOOD + "x[^1]\n\n" + body)
                self.assertEqual(1, code, rec["observed_result"])
                self.assertEqual(1, rec["defect_count"])
                self.assertEqual([], unsupported_reasons(rec))

    def test_an_undefined_reference_inside_a_footnote_is_a_defect(self):
        code, rec = self.links(GOOD + "x[^1]\n\n[^1]: [RFC][nope]\n")
        self.assertEqual([("undefined_reference", 5)], lines_of(rec))

    def test_footnote_references_are_never_undefined_references(self):
        code, rec = self.links(GOOD + "Claim[^1][^2]. And [text][^1].\n\n[^1]: a b\n[^2]: c d\n")
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual([], unsupported_reasons(rec))

    def test_footnote_note_is_emitted_by_md_tables_too_and_once_per_file(self):
        md = GOOD + "Text[^n].\n\n[^n]: First\n\n    | a | b |\n\n" + "x\n\n    [\n\n" * 50
        code, rec = self.tables(md)
        self.assertEqual(["footnote_continuation_not_scanned"], unsupported_reasons(rec))
        code, rec = self.links(md)
        self.assertEqual(["footnote_continuation_not_scanned"], unsupported_reasons(rec))


class NestedBracketReferenceTests(ParserCase):
    def test_undefined_references_whose_text_contains_brackets_are_defects(self):
        for md in ("See [[1]][paper]\n", "[the [beta] guide][guide]\n", "[[docs]][docs]\n"):
            with self.subTest(md):
                code, rec = self.links(GOOD + md)
                self.assertEqual([("undefined_reference", 3)], lines_of(rec))

    def test_defined_nested_bracket_reference_is_a_link(self):
        code, rec = self.links("[a [b] c][r]\n\n[r]: README.md\n")
        self.assertEqual(0, code, rec["findings"])

    def test_bracket_heavy_hostile_text_is_parsed_not_stuck(self):
        for body in ("[a " * 30000, "[a]" * 30000, "[[a]" * 20000, "[a [b]" * 20000, "]" * 50000 + "[" * 50000):
            with self.subTest(body[:8]):
                code, rec = self.links(GOOD + body + "\n")
                self.assertNotEqual(2, code, rec["missing_prerequisite"])


class RawHtmlTests(ParserCase):
    def test_greater_than_inside_a_quoted_attribute_does_not_hide_the_link(self):
        code, rec = self.links(GOOD + '<img alt="A -> B" src="img/missing.png">\n')
        self.assertEqual(["html_link"], unsupported_reasons(rec))

    def test_a_block_that_starts_with_a_comment_is_still_scanned(self):
        code, rec = self.links(GOOD + '<!-- logo --> <img src="img/missing.png">\n')
        self.assertEqual(["html_link"], unsupported_reasons(rec))
        code, rec = self.links(GOOD + "<!-- x --> [a](docs/missing.md)\n")
        self.assertEqual(["link_text_in_html_block"], unsupported_reasons(rec))

    def test_only_the_href_or_src_attribute_counts(self):
        code, rec = self.links(GOOD + '<img alt="src=img/x.png" title="href=y.md" width="5">\n')
        self.assertEqual([], unsupported_reasons(rec))

    def test_unclosed_raw_text_blocks_are_reported(self):
        for tag in ("pre", "script", "style", "textarea"):
            with self.subTest(tag):
                code, rec = self.links(GOOD + f"<{tag}>\nunclosed\n\n[a](docs/missing.md)\n")
                self.assertEqual(["unterminated_html_raw_block"], unsupported_reasons(rec))
        code, rec = self.links(GOOD + "<pre>\nclosed\n</pre>\n")
        self.assertEqual([], unsupported_reasons(rec))

    def test_data_id_is_not_an_anchor(self):
        code, rec = self.links(GOOD + "[a](other.md#nope)\n", files={"other.md": '<div data-id="x"></div>\n\n# T\n'})
        self.assertEqual([("anchor_not_found", 3)], lines_of(rec))
        code, rec = self.links(GOOD + "[a](other.md#nope)\n", files={"other.md": '<div id="x"></div>\n\n# T\n'})
        self.assertEqual(["anchor_may_use_unsupported_syntax"], unsupported_reasons(rec))

    def test_notes_make_anchors_unprovable(self):
        # an unterminated fence in the target means headings after it may be hidden: not a defect
        code, rec = self.links(GOOD + "[a](other.md#nope)\n", files={"other.md": "# T\n\n```\n# Hidden\n"})
        self.assertEqual([], lines_of(rec))
        self.assertEqual(["anchor_may_use_unsupported_syntax", "unterminated_fence"], unsupported_reasons(rec))
        parser, _ = cm.load_parser()
        self.assertTrue(cm.parse_markdown(parser, b"# T\n\n```\n").anchors_unprovable)
        self.assertFalse(cm.parse_markdown(parser, b"# T\n").anchors_unprovable)


class SilentTableShapeTests(ParserCase):
    def test_table_right_after_a_details_line_is_reported(self):
        code, rec = self.tables(GOOD + "<details><summary>X</summary>\n| a | b |\n|---|---|\n| 1 |\n")
        self.assertEqual(["table_in_html_block"], unsupported_reasons(rec))

    def test_blank_line_between_header_and_delimiter_is_reported(self):
        code, rec = self.tables(GOOD + "| a | b |\n\n|---|---|\n| 1 |\n")
        self.assertEqual(["orphan_delimiter_row"], unsupported_reasons(rec))
        self.assertEqual(5, rec["unsupported"][0]["line"])

    def test_near_miss_delimiter_rows_are_reported(self):
        for row in ("|---|---||", "|---|- -|"):
            with self.subTest(row):
                code, rec = self.tables(GOOD + f"| a | b |\n{row}\n| 1 | 2 |\n")
                self.assertEqual(["malformed_delimiter_row"], unsupported_reasons(rec))

    def test_ordinary_prose_with_pipes_and_dashes_raises_no_note(self):
        code, rec = self.tables(GOOD + "Use a | b or c -- d.\nOption - value | other\n\nPlain text\n---\n")
        self.assertEqual([], unsupported_reasons(rec))


class HeadingSlugTests(ParserCase):
    def test_leading_image_or_html_leaves_a_leading_hyphen_and_no_alt_text(self):
        md = ("# ![Logo](img/logo.png) Project\n\n# <img src=\"https://example.invalid/x.png\"> Title\n\n"
              "[a](#-project)\n\n[b](#-title)\n\n[c](#project)\n\n[d](#title)\n\n[e](#logo-project)\n")
        code, rec = self.links(md, files={"img/logo.png": "x"})
        self.assertEqual([("anchor_not_found", 9), ("anchor_not_found", 11), ("anchor_not_found", 13)], lines_of(rec))


class FenceAndImageAltTests(ParserCase):
    def test_a_four_backtick_fence_closed_by_three_is_unterminated(self):
        code, rec = self.links(GOOD + "````\n[a](docs/missing.md)\n```\n")
        self.assertEqual(["unterminated_fence"], unsupported_reasons(rec))
        code, rec = self.links(GOOD + "````\n[a](docs/missing.md)\n`````\n")
        self.assertEqual([], unsupported_reasons(rec))
        code, rec = self.links(GOOD + "```\nx\n````\n")
        self.assertEqual([], unsupported_reasons(rec), "a longer closing fence is valid")

    def test_links_inside_image_alt_text_are_links(self):
        # CommonMark parses `[b](c.md)` inside an image description as a link (rendering uses only its
        # text), so the tool checks it and the image source separately.
        code, rec = self.links(GOOD + "![a [b](docs/missing.md)](img/missing.png)\n")
        self.assertEqual([("file_target_missing", 3), ("image_target_missing", 3)], lines_of(rec))
        self.assertEqual(1, cats(rec)["image"])
        self.assertEqual(1, cats(rec)["file_target"] - 1, "README.md plus the inner link")

    def test_images_nested_in_image_alt_text_are_checked(self):
        code, rec = self.links(GOOD + "![a ![b](img/inner-missing.png)](img/outer-missing.png)\n")
        self.assertEqual([("image_target_missing", 3), ("image_target_missing", 3)], lines_of(rec))


class ParserImportTests(RepoTestCase):
    def test_a_package_that_exits_during_import_is_a_missing_prerequisite(self):
        class Exiting:
            def find_spec(self, name, path=None, target=None):
                if name == "markdown_it":
                    raise SystemExit(3)
                return None

        finder = Exiting()
        sys.modules.pop("markdown_it", None)
        sys.meta_path.insert(0, finder)
        try:
            with self.assertRaises(cm.Prerequisite) as ctx:
                cm.load_parser()
        finally:
            sys.meta_path.remove(finder)
            import markdown_it  # noqa: F401 - restore for the other tests
        self.assertEqual("markdown_parser_missing", ctx.exception.code)


class MissingParserTests(RepoTestCase):
    def _blocked(self):
        return mock.patch.dict(sys.modules, {"markdown_it": None})

    def test_md_links_and_md_tables_exit_two_with_a_stable_code_and_no_traceback(self):
        repo, base, head = self.make({"README.md": "# Ok\n"}, {"a.md": "[x](README.md)\n| a |\n|---|\n| 1 |\n"})
        for command in ("md-links", "md-tables"):
            with self.subTest(command), self._blocked():
                code, out, err = run_tool([command, "--repository", LABEL, "--base", base, "--head", head,
                                           "--repo", str(repo.path), "--json"])
                rec = json.loads(out)
                self.assertEqual(2, code)
                self.assertEqual("markdown_parser_missing", rec["missing_prerequisite"])
                self.assertEqual("", err)
                self.assertNotIn("Traceback", out)
                self.assertEqual(0, rec["defect_count"])
                self.assertEqual([], [e.message for e in Draft202012Validator(
                    json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))).iter_errors(rec)])

    def test_diff_check_works_without_the_parser(self):
        repo, base, head = self.make({"README.md": "# Ok\n"}, {"a.md": "bad   \n"})
        with self._blocked():
            code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(1, code)
        self.assertEqual(1, rec["defect_count"])
        self.assertNotIn("markdown-it-py", rec["tool_versions"])

    def test_parser_version_is_recorded_for_markdown_checks_only(self):
        repo, base, head = self.make({"README.md": "# Ok\n"}, {"a.md": "[x](README.md)\n| a |\n|---|\n| 1 |\n"})
        for command in ("md-links", "md-tables"):
            code, rec = run_check(repo, command, base, head)
            self.assertEqual(0, code)
            self.assertRegex(rec["tool_versions"]["markdown-it-py"], r"^\d+\.\d+")
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertNotIn("markdown-it-py", rec["tool_versions"])

    def test_a_markdown_it_package_inside_the_checked_repository_is_never_imported(self):
        repo = SyntheticRepo()
        self.addCleanup(repo.close)
        marker = repo.path / "IMPORTED"
        planted = f"open({str(marker)!r}, 'w').write('x')\n"
        base = repo.commit({"README.md": "# Ok\n"})
        head = repo.commit({"markdown_it/__init__.py": planted, "tools/__init__.py": planted, "a.md": "[x](README.md)\n"})
        proc = subprocess.run(  # noqa: S603 - fixed argv, runs this repository's tool against a synthetic repo
            [sys.executable, str(ROOT / "tools" / "reproduce_claims.py"), "md-links", "--repository", LABEL,
             "--base", base, "--head", head, "--repo", ".", "--json"],
            cwd=repo.path, capture_output=True, timeout=HANG_GUARD_SECONDS, shell=False)
        self.assertEqual(0, proc.returncode, proc.stdout[-300:])
        self.assertFalse(marker.exists(), "the checked repository's code must never be imported")
        self.assertEqual(1, json.loads(proc.stdout)["population"]["count"])


class SizeCapAndHostileInputTests(RepoTestCase):
    """Inputs built to make a parser slow or to hide links. Results are asserted, not timings."""

    PATTERNS = ["[", "- ", "> ", "[a](", "[a](<", "<a ", "`", "*", "![", "[a][", "x\n\n    [\n\n",
                "[a [b]][", "<img alt=\"", "<a href='"]
    ALLOWED = {"nesting_limit_reached", "unparseable_link_destination", "unparsed_link_items_truncated",
               "html_link", "unterminated_fence", "unterminated_html_comment", "notes_truncated",
               "link_text_in_html_block"}

    def _run(self, md):
        repo, base, head = self.make({"README.md": "# Ok\n"}, {"p.md": md})
        proc = subprocess.run(  # noqa: S603 - fixed argv
            [sys.executable, str(ROOT / "tools" / "reproduce_claims.py"), "md-links", "--repository", LABEL,
             "--base", base, "--head", head, "--repo", str(repo.path), "--json", "--paths", "p.md"],
            capture_output=True, timeout=HANG_GUARD_SECONDS, shell=False)
        rec = json.loads(proc.stdout)
        self.assertEqual(rec["exit_status"], proc.returncode)
        return proc.returncode, rec

    def test_each_hostile_pattern_near_the_cap_is_parsed_and_the_link_after_it_is_still_found(self):
        tail = "\n\n[broken](missing.md)\n"
        for unit in self.PATTERNS:
            if unit == "`":
                continue  # a run of backticks is a code fence that never closes: see the next test
            with self.subTest(unit=unit):
                body = (unit * (cm.MAX_FILE_BYTES // len(unit)))[:cm.MAX_FILE_BYTES - len(tail) - 10]
                self.assertLessEqual(len((body + tail).encode()), cm.MAX_FILE_BYTES)
                code, rec = self._run(body + tail)
                self.assertNotEqual(2, code, rec["missing_prerequisite"])
                self.assertNotIn("file_too_large", unsupported_reasons(rec))
                self.assertIn("file_target_missing", rules(rec), "the real broken link after the hostile text must be found")
                self.assertLessEqual({u["reason"] for u in rec["unsupported"]}, self.ALLOWED)

    def test_a_giant_backtick_run_is_an_unterminated_fence_and_says_so(self):
        body = "`" * (cm.MAX_FILE_BYTES - 100)
        code, rec = self._run(body + "\n\n[broken](missing.md)\n")
        self.assertEqual(["unterminated_fence"], unsupported_reasons(rec))
        self.assertEqual(3, code, "the tail is inside the fence (CommonMark), so nothing was validated")

    def test_listed_fragments_are_bounded_and_the_rest_is_summarised(self):
        code, rec = self._run("[a](b c) " * 5000 + "\n")
        reasons = unsupported_reasons(rec)
        self.assertEqual(cm.MAX_LISTED_PER_FILE, reasons.count("unparseable_link_destination"))
        self.assertEqual(1, reasons.count("unparsed_link_items_truncated"))
        self.assertEqual(3, code, "nothing was validated, so there is no population")

    def test_file_exactly_at_the_cap_is_parsed_and_one_byte_more_is_unsupported(self):
        line = "[a](README.md)\n"
        at_cap = line * (cm.MAX_FILE_BYTES // len(line))
        at_cap += "x" * (cm.MAX_FILE_BYTES - len(at_cap))
        self.assertEqual(cm.MAX_FILE_BYTES, len(at_cap.encode()))
        code, rec = self._run(at_cap)
        self.assertEqual([], unsupported_reasons(rec))
        self.assertEqual(cm.MAX_FILE_BYTES // len(line), cats(rec)["file_target"])
        code, rec = self._run(at_cap + "x")
        self.assertEqual(["file_too_large"], unsupported_reasons(rec))
        self.assertEqual(3, code)
        self.assertEqual(0, rec["population"]["count"])

    def test_table_defects_listing_is_bounded_but_the_count_is_exact(self):
        repo, base, head = self.make({"README.md": "x\n"}, {"t.md": "| a | b |\n|---|---|\n" + "| 1 |\n" * 3000})
        code, rec = run_check(repo, "md-tables", base, head, "--paths", "t.md")
        self.assertEqual(1, code)
        self.assertEqual(3000, rec["defect_count"])
        self.assertEqual(3000, rec["changed_subset"]["defect_count"])
        self.assertEqual(cm.MAX_LISTED_PER_FILE, len(rules(rec)))
        self.assertEqual(["findings_truncated"], rules(rec, "warning"))

    def test_a_defect_after_the_listing_cap_still_counts_and_fails_the_run(self):
        # 250 raw relative links fill the unsupported listing; the undefined reference after them must still fail
        code, rec = self._run(GOOD + '<a href="x.md">y</a> ' * 250 + "\n\n[a][undefined]\n")
        self.assertEqual(1, code)
        self.assertEqual(1, rec["defect_count"])
        self.assertEqual([("undefined_reference", 5)], lines_of(rec))
        self.assertIn("unparsed_link_items_truncated", unsupported_reasons(rec))

    def test_undefined_references_beyond_the_cap_are_counted_not_dropped(self):
        code, rec = self._run(GOOD + "[a][nope]\n\n" * 500)
        self.assertEqual(1, code)
        self.assertEqual(500, rec["defect_count"])
        self.assertEqual(500, cats(rec)["undefined_reference"])
        self.assertEqual(cm.MAX_LISTED_PER_FILE, len(rules(rec)))
        self.assertEqual(["findings_truncated"], rules(rec, "warning"))

    def test_nesting_beyond_the_parser_limit_is_reported_with_the_dropped_tail(self):
        code, rec = self._run("> " * 300 + "[hidden](missing.md)\n\n" + GOOD)
        self.assertEqual(["nesting_limit_reached"], unsupported_reasons(rec))


class CodexEdgeCaseTests(ParserCase):
    def test_a_pipe_after_any_number_of_backslashes_does_not_split(self):
        # expected cells were read from GitHub's own rendering of these rows
        cases = {r"| x | a\\|": 2, r"| x | a\\ |": 2, r"| x | a\|": 2, r"| x\\| y |": 1, r"| x\| y |": 1,
                 r"| x\\\| y |": 1, r"| x | a\\\|": 2, r"x | a\\|b": 2, "| a | b |": 2, "a": 1}
        for row, cells in cases.items():
            with self.subTest(row=row):
                self.assertEqual(cells, len(cm.split_row(row)))
        code, rec = self.tables("| a | b |\n|---|---|\n| x | a\\\\|\n")
        self.assertEqual((0, 0), (code, rec["defect_count"]))

    def test_a_drive_letter_is_a_missing_path_not_an_external_url(self):
        code, rec = self.links("[a](C:/docs/guide.md) [b](ab:thing)\n")
        self.assertEqual((1, ["file_target_missing"], 1), (code, rules(rec), cats(rec)["external_not_fetched"]))


class LongHeadingTests(ParserCase):
    def test_raw_html_headings_make_a_missing_anchor_unsupported_not_a_defect(self):
        code, rec = self.links('<h1 align="center">My Project</h1>\n\n[top](#my-project) [ok](README.md)\n')
        self.assertEqual((0, 0, ["anchor_may_use_unsupported_syntax"]), (code, rec["defect_count"], unsupported_reasons(rec)))
        code, rec = self.links("<h2>Use</h2>\n\n## Use\n\n[second](#use-1) [first](#use)\n")
        self.assertEqual((0, 0, ["anchor_may_use_unsupported_syntax"]), (code, rec["defect_count"], unsupported_reasons(rec)))

    def test_slug_characters_follow_github(self):
        cases = {"CO\u2082 emissions": "co-emissions", "10 m\u00b2 \u00bd \u2460": "10-m--", "Caf\u00e9 \u4e2d\u6587 a_b": "caf\u00e9-\u4e2d\u6587-a_b",
                 "Part \u2167": "part-\u2177", "\u0967 one": "\u0967-one"}
        for heading, slug in cases.items():
            with self.subTest(heading=heading):
                self.assertEqual(slug, cm.github_slug(heading))
        code, rec = self.links("## CO\u2082 emissions\n\n[good](#co-emissions) [bad](#co\u2082-emissions)\n")
        self.assertEqual((1, ["#co\u2082-emissions"]), (code, [f["detail"] for f in rec["findings"]]))

    def test_a_heading_wrapped_over_two_lines_joins_without_a_hyphen(self):
        code, rec = self.links("Set\ntwo\n===\n\n[good](#settwo) [bad](#set-two)\n")
        self.assertEqual((1, ["#set-two"]), (code, [f["detail"] for f in rec["findings"]]))

    def test_long_headings_keep_their_full_anchor(self):
        stem = "a" * 1500
        doc = f"# {stem}x\n\n# {stem}y\n\n[one](#{stem}x) [two](#{stem}y)\n"
        code, rec = self.links(doc)
        self.assertEqual((0, 2, 0), (code, cats(rec)["anchor"], rec["defect_count"]))
        # neither a shortened anchor nor an invented duplicate suffix exists
        code, rec = self.links(doc + f"\n[cut](#{stem[:1000]}) [dup](#{stem[:1000]}-1)\n")
        self.assertEqual((1, 2), (code, rec["defect_count"]))


if __name__ == "__main__":
    unittest.main()
