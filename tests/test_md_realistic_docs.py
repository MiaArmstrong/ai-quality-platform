"""Realistic README-style documents with hand-written expected results (issue #14).

Each document is synthetic and the expected defects were written by hand from the
CommonMark and GFM rules and from what a reader of the document would call broken, NOT by
running the tool or the parser. A case lists, for md-links and md-tables, the defects as
(rule, line) pairs and the unsupported reasons the tool must report.
"""

from __future__ import annotations

import unittest

from tests.claims_support import pr_repo, run_check

BASE_FILES = {
    "README.md": "# Project\n",
    "CONTRIBUTING.md": "How to contribute\n",
    "LICENSE": "license text\n",
    "docs/install.md": "# Install\n\n## Linux\n",
    "docs/usage.md": "# Usage\n",
    "docs/a(1).md": "numbered\n",
    "img/logo.png": b"png",
    "img/shot.png": b"png",
}

TAB = "\t"

# name, path, document, link defects, link unsupported, table defects, table unsupported
CASES = [
    ("wrapped link text after inline code with a pipe", "doc.md",
     "# Project\n\nRun `ps | grep app`, then read the [installation\nguide](docs/install-guide.md) before you start.\n\n"
     "See also the [usage\nguide](docs/usage.md).\n",
     [("file_target_missing", 3)], [], [], []),

    ("badges and logo images", "doc.md",
     "# Project\n\n[![Build](https://img.shields.io/ci.svg)](https://ci.example.invalid/run)\n"
     "[![License](https://img.shields.io/l.svg)](LICENSE)\n[![Docs](https://img.shields.io/d.svg)](docs/missing-docs.md)\n\n"
     "![Logo](img/logo.png) ![Gone](img/gone.png)\n",
     [("file_target_missing", 5), ("image_target_missing", 7)], [], [], []),

    ("table inside a list item and inside a details block", "doc.md",
     "# Options\n\n- Flags:\n\n  | Flag | Meaning |\n  |------|---------|\n  | `-v` | verbose |\n  | `-q` |\n\n- Done\n\n"
     "<details>\n<summary>More</summary>\n\n| Name | Value |\n|------|-------|\n| a | 1 | 2 |\n\n</details>\n",
     [], [], [("body_row_cell_mismatch", 8), ("body_row_cell_mismatch", 17)], []),

    ("CRLF line endings", "doc.md",
     "# Title\r\n\r\nSee the [guide](docs/nope.md).\r\n\r\n| a | b |\r\n|---|---|\r\n| 1 |\r\n",
     [("file_target_missing", 3)], [], [("body_row_cell_mismatch", 7)], []),

    ("HTML comments hide links, visible text does not", "doc.md",
     "<!-- [hidden](missing-a.md) -->\n# Title\n\n<!--\n[multi](missing-b.md)\n-->\n\n"
     "Visible [bad](missing-c.md) and <!-- [inline](missing-d.md) --> more.\n\n"
     "text <!-- start\n[x](missing-e.md) end --> tail [ok](README.md)\n",
     [("file_target_missing", 8)], [], [], []),

    ("reference-style links with a missing target and an undefined label", "doc.md",
     "# Project\n\nRead the [guide][g], the [FAQ][], and [Contributing].\n"
     "Also see the [changelog][log] and the [old notes][notes].\n\n"
     "[g]: docs/usage.md \"Usage\"\n[faq]: docs/faq.md\n[contributing]: CONTRIBUTING.md\n[log]: <docs/change log.md>\n",
     [("file_target_missing", 3), ("file_target_missing", 4), ("undefined_reference", 4)], [], [], []),

    ("changelog with version headings, a pipe in code and a bad anchor", "doc.md",
     "# Changelog\n\n## [1.2.0] - 2020-02-01\n### Fixed\n- Handle `a | b` filters ([#12](https://example.invalid/pr/12))\n"
     "- Docs: see [install](docs/install.md#linux) and [bad anchor](docs/install.md#windows)\n\n"
     "## [1.1.0]\n- First release, see [notes](docs/release-notes.md)\n\n"
     "[1.2.0]: https://example.invalid/compare/1.1.0...1.2.0\n[1.1.0]: https://example.invalid/releases/1.1.0\n",
     [("anchor_not_found", 6), ("file_target_missing", 9)], [], [], []),

    ("numbered steps with fenced code between them", "doc.md",
     "# Setup\n\n1. Clone the repo:\n\n   ```bash\n   git clone https://example.invalid/x.git   # [docs](ignored-in-code.md)\n   ```\n\n"
     "2. Build:\n\n   ```bash\n   make\n   ```\n\n3. Read the [troubleshooting page](docs/troubleshooting.md).\n",
     [("file_target_missing", 15)], [], [], []),

    ("admonitions with a link wrapped inside the quote", "doc.md",
     "> [!NOTE]\n> Use the [long\n> upgrade guide](docs/upgrade.md) first.\n\n> **Warning**\n> See [usage](docs/usage.md).\n",
     [("file_target_missing", 2)], [], [], []),

    ("table without outer pipes, escaped pipe in code, links in cells", "doc.md",
     "Command | Docs\n--- | ---\n`a \\| b` | [x](docs/usage.md)\n`c` | [y](docs/missing-y.md)\n`d`\n",
     [("file_target_missing", 4)], [], [("body_row_cell_mismatch", 5)], []),

    ("all-contributors HTML table with comments", "doc.md",
     "# Thanks\n\n<!-- ALL-CONTRIBUTORS-LIST:START -->\n<table>\n  <tr>\n"
     "    <td><a href=\"https://example.invalid/u1\"><img src=\"https://example.invalid/u1.png\" width=\"50\"/></a></td>\n"
     "    <td><a href=\"docs/people.md\"><img src=\"img/logo.png\" width=\"50\"/></a></td>\n  </tr>\n</table>\n"
     "<!-- ALL-CONTRIBUTORS-LIST:END -->\n\nThanks to [everyone](docs/usage.md).\n",
     [], ["html_link", "html_link"], [], ["html_table"]),

    ("centered logo block and a broken link", "doc.md",
     "<p align=\"center\">\n  <img src=\"img/logo.png\" alt=\"Logo\" width=\"120\">\n</p>\n\n"
     "<h1 align=\"center\">Project</h1>\n\nIntro with a [broken link](docs/gone.md).\n",
     [("file_target_missing", 7)], ["html_link"], [], []),

    ("footnotes with an indented continuation paragraph", "doc.md",
     "# Notes\n\nClaim[^1] and more[^2].\n\n[^1]: See the [spec](docs/spec.md).\n[^2]: Plain note.\n\n"
     "    Continued with a [link](docs/missing-cont.md).\n",
     [("file_target_missing", 5)], ["footnote_continuation_not_scanned"], [], ["footnote_continuation_not_scanned"]),

    ("table of contents with duplicate headings", "doc.md",
     "# Guide\n\n## Table of contents\n\n- [Install](#install)\n- [Usage](#usage-1)\n- [FAQ](#faq)\n"
     "- [Run](#install--run-linux)\n\n## Install\n\n## Usage\n\n## Usage\n\n## Install & Run (Linux)\n",
     [("anchor_not_found", 7)], [], [], []),

    ("tab-indented nested list with code", "doc.md",
     f"- One\n{TAB}- Two\n\n{TAB}{TAB}```sh\n{TAB}{TAB}ls\n{TAB}{TAB}```\n\n{TAB}- See [broken](docs/gone.md)\n",
     [("file_target_missing", 8)], [], [], []),

    ("setext headings and a thematic break", "doc.md",
     "Project\n=======\n\nSee [setup](#setup-notes) and [missing](#nope).\n\nSetup Notes\n-----------\n\n* * *\n\nText.\n",
     [("anchor_not_found", 4)], [], [], []),

    ("image reference nested in a link, unused definition", "doc.md",
     "[![Shot][shot]](docs/usage.md)\n\n[shot]: img/shot.png\n[unused]: img/missing-unused.png\n",
     [("file_target_missing", 4)], [], [], []),

    ("destinations with parentheses, spaces and a wiki URL", "doc.md",
     "See [wiki](https://example.invalid/wiki/A_(b)) and [spaced](<docs/my notes.md>) and [paren](docs/a(1).md).\n",
     [("file_target_missing", 1)], [], [], []),

    ("relative links from a nested document", "docs/guide/page.md",
     "# Page\n\n[up](../usage.md) [root](../../README.md) [out](../../../x.md) [sibling](missing-sibling.md)\n",
     [("escapes_repository_root", 3), ("file_target_missing", 3)], [], [], []),

    ("undefined reference links and a table row with extra cells", "doc.md",
     "# API\n\nSee [the client][client] and [server][].\n\n| Method | Path |\n|--------|------|\n| GET | /a | extra |\n\n"
     "[server]: docs/usage.md\n",
     [("undefined_reference", 3)], [], [("body_row_cell_mismatch", 7)], []),

    ("footnote definitions hold working links", "doc.md",
     "# Notes\n\nClaim[^1] and more[^2].\n\n[^1]: See the [spec](docs/spec.md).\n[^2]: [RFC](docs/rfc-gone.md)\n\n"
     "Two[^1][^2] and [text][^1].\n",
     [("file_target_missing", 5), ("file_target_missing", 6)], [], [], []),

    ("undefined references with brackets in their text", "doc.md",
     "# Refs\n\nSee [[1]][paper] and [the [beta] guide][guide].\n\n[other]: README.md\n",
     [("undefined_reference", 3), ("undefined_reference", 3)], [], [], []),

    ("raw HTML images with a greater-than in an attribute and after a comment", "doc.md",
     "# Logos\n\n<img alt=\"A -> B\" src=\"img/missing.png\">\n\n<!-- logo --> <img src=\"img/missing2.png\">\n",
     [], ["html_link", "html_link"], [], []),

    ("unclosed pre block swallows the rest", "doc.md",
     "# Example\n\n<pre>\nsome output\n\nSee [guide](docs/gone.md).\n",
     [], ["unterminated_html_raw_block"], [], ["unterminated_html_raw_block"]),

    ("tables GitHub will not render", "doc.md",
     "# Tables\n\n<details><summary>X</summary>\n| a | b |\n|---|---|\n| 1 | 2 |\n</details>\n\n"
     "| c | d |\n\n|---|---|\n| 1 | 2 |\n\n| e | f |\n|---|---||\n| 1 | 2 |\n",
     [], [], [], ["malformed_delimiter_row", "orphan_delimiter_row", "table_in_html_block"]),

    ("headings that start with an image or a tag", "doc.md",
     "# ![Logo](img/logo.png) Project\n\n# <img src=\"https://example.invalid/x.png\"> Title\n\n"
     "[a](#-project)\n[b](#-title)\n[c](#project)\n[d](#title)\n",
     [("anchor_not_found", 7), ("anchor_not_found", 8)], [], [], []),

    ("div with a data-id attribute is not an anchor", "doc.md",
     "<div data-id=\"x\"></div>\n\n# Real\n\n[ok](#real) [bad](#data-id) [bad2](#x)\n",
     [("anchor_not_found", 5), ("anchor_not_found", 5)], [], [], []),

    ("shell prompt with pipes and a task list", "doc.md",
     "# Tips\n\n```console\n$ cat log | grep '[error](x)' | sort\n```\n\n- [x] Install\n- [ ] Read the [guide](docs/guide-gone.md)\n",
     [("file_target_missing", 8)], [], [], []),
]


class RealisticDocumentTests(unittest.TestCase):
    def test_there_are_at_least_fifteen_documents_covering_the_required_shapes(self):
        self.assertGreaterEqual(len(CASES), 15)
        joined = "\n".join(c[2] for c in CASES)
        for needle in ("[installation\nguide]", "<details>", "![Logo]", "\r\n", "<!--", "|---"):
            self.assertIn(needle, joined)
        self.assertEqual(len(CASES), len({c[0] for c in CASES}))

    def test_every_document_has_the_hand_written_result(self):
        for name, path, text, link_defects, link_unsupported, table_defects, table_unsupported in CASES:
            with self.subTest(name):
                repo, base, head = pr_repo(BASE_FILES, {path: text.encode("utf-8")})
                self.addCleanup(repo.close)
                for command, defects, unsupported in (
                    ("md-links", link_defects, link_unsupported),
                    ("md-tables", table_defects, table_unsupported),
                ):
                    code, rec = run_check(repo, command, base, head, "--paths", path)
                    got = sorted((f["rule"], f["line"]) for f in rec["findings"] if f["severity"] == "defect")
                    self.assertEqual(sorted(defects), got, f"{command}: {rec['observed_result']}")
                    self.assertEqual(sorted(unsupported), sorted(u["reason"] for u in rec["unsupported"]), command)
                    if defects:
                        self.assertEqual(1, code)


if __name__ == "__main__":
    unittest.main()
