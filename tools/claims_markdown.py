"""Markdown parsing for tools/reproduce_claims.py (issue #14), built on markdown-it-py.

Links, images, headings, tables and code are taken from markdown-it-py's tokens
(CommonMark plus GFM tables). This module never scans Markdown text with its own block
or inline grammar. The extra logic here only covers what the parser does not report,
and it fails towards `unsupported`, never towards silence:

- Undefined references. The parser renders `[x][ref]` with no definition as plain text,
  so the text tokens of every inline run are searched for a leftover `[x][ref]`. A
  defined label that the parser still did not resolve is reported as unsupported.
- Failed inline links. A leftover `](` in plain text means a link whose destination the
  parser rejected (for example a space in the destination). It is reported as
  unsupported, never counted.
- Failed reference definitions. A line that starts with `[label]:` but is still text.
- Table cell counts. The parser drops body cells beyond the header width and splits
  pipes differently from GitHub inside code spans, so each row's cells are recounted
  from its source line with the GFM rule (an unescaped pipe always splits a cell).
  A header/delimiter pair that does not match is reported as "not a table in GFM",
  also when the parser alone would have accepted it.
- Raw HTML links and images (`<a href>`, `<img src>`), which are not Markdown links.
- Constructs the parser silently swallows: fences and comments that are never closed,
  nesting beyond the parser's limit, and footnote continuation paragraphs.

Line numbers come from the parser's block `map` plus the line breaks inside the
paragraph, so they are exact for ordinary text; for a link inside a code span that
wraps lines the block's start line is the worst case.

Never imported from the repository being checked: the parser comes from the
interpreter's own site-packages, and the checked repository is only ever read through
git objects.
"""
from __future__ import annotations

import bisect
import re
import sys
from dataclasses import dataclass, field
from typing import Any

if __package__ in (None, ""):  # imported by path: make `tools` importable
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.claims_evidence import Prerequisite  # noqa: E402

MAX_FILE_BYTES = 200_000  # larger Markdown files are reported as unsupported, not parsed
MAX_NESTING = 100  # parser nesting limit; deeper content is dropped by the parser, so it is reported
HEADING_TEXT_CAP = 1000  # longest heading text rendered for a slug
MAX_LISTED_PER_FILE = 200  # unparsed-link fragments and table findings listed per file; the rest is summarised

# placeholders used when the text tokens of one inline run are joined into a string
ESCAPED, OTHER = "\x00", "\x01"
MARKER_CHARS = ESCAPED + OTHER

SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]+:")
HTML_LINK_RE = re.compile(
    r"<(?:a|img)\s[^>]{0,500}?\b(?:href|src)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'>]+))", re.I)
HTML_ANCHOR_RE = re.compile(r"<[a-zA-Z][^>]{0,300}?\b(?:id|name)\s*=", re.I)
HTML_TABLE_RE = re.compile(r"<table\b", re.I)
RAW_TEXT_BLOCK_RE = re.compile(r"^\s*(?:<!|<\?|<(?:pre|script|style|textarea)(?=[\s>]|$))", re.I)
REFERENCE_ATTEMPT_RE = re.compile(r"\[([^\[\]]*)\]\[([^\[\]]*)\]")
DEFINITION_LIKE_RE = re.compile(r"^[ \t]*\[(?!\^)[^\[\]" + MARKER_CHARS + r"]+\]:", re.M)
DELIM_CELL_RE = re.compile(r"^:?-+:?$")
CONTAINER_PREFIX_RE = re.compile(r"^[ \t]*(?:>[ \t]?|(?:[-*+]|\d{1,9}[.)])(?:[ \t]+|$))")
FOOTNOTE_DEFINITION_RE = re.compile(r"^ {0,3}\[\^[^\]\s]+\]:", re.M)


@dataclass
class LinkItem:
    line: int
    kind: str  # inline | image | autolink | reference | reference_image | definition | html
    dest: str | None  # destination after CommonMark unescaping, None when unsupported/undefined
    problem: str = ""  # undefined_reference | unparseable_link_destination | html_link | ...
    detail: str = ""


@dataclass
class TableResult:
    line: int
    verdict: str  # table | not_a_table
    findings: list[tuple[int, str, str]] = field(default_factory=list)  # (line, rule, detail)


@dataclass
class ParsedDoc:
    links: list[LinkItem] = field(default_factory=list)
    slugs: list[str] = field(default_factory=list)
    html_anchor: bool = False  # raw HTML id/name anchors exist: anchor absence is not provable
    tables: list[TableResult] = field(default_factory=list)
    html_tables: list[int] = field(default_factory=list)
    notes: list[tuple[int, str, str]] = field(default_factory=list)  # (line, reason, detail), both commands
    link_notes: list[tuple[int, str, str]] = field(default_factory=list)  # md-links only

    @property
    def anchors_unprovable(self) -> bool:
        return self.html_anchor or bool(self.notes)


@dataclass
class Unreadable:
    reason: str  # file_too_large | not_utf8


def load_parser() -> tuple[Any, str]:
    """-> (configured MarkdownIt instance, parser version). Prerequisite when not installed."""
    try:
        import markdown_it
        from markdown_it import MarkdownIt
    except ImportError as exc:  # noqa: PERF203
        raise Prerequisite("markdown_parser_missing") from exc
    parser = MarkdownIt("commonmark", {"maxNesting": MAX_NESTING, "store_labels": True})
    parser.enable("table")
    parser.disable("text_join")  # keeps escapes and entities as separate tokens
    parser.validateLink = lambda url: True  # never drop a link because of its scheme
    parser.normalizeLink = lambda url: url  # destinations stay as written (after unescaping)
    return parser, str(getattr(markdown_it, "__version__", "unknown"))


def split_lines(text: str) -> list[str]:
    return re.split(r"\r\n|\n|\r", text.lstrip("﻿"))


def parse_markdown(parser: Any, blob: bytes) -> ParsedDoc | Unreadable:
    """Parse one Markdown blob. Oversized or non-UTF-8 files are unsupported."""
    if len(blob) > MAX_FILE_BYTES:
        return Unreadable("file_too_large")
    try:
        text = blob.decode("utf-8-sig")
    except UnicodeDecodeError:
        return Unreadable("not_utf8")
    return _Extractor(parser, text).run()


# ---------------------------------------------------------------------- table rows

def split_row(line: str) -> list[str]:
    """Cells of a GFM table row: an unescaped pipe always splits, also inside code spans."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells, cur, i = [], [], 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s):
            cur.append(s[i:i + 2])
            i += 2
            continue
        if ch == "|":
            cells.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    cells.append("".join(cur))
    return cells


def is_delimiter_row(line: str) -> bool:
    if "|" not in line:
        return False
    cells = [c.strip() for c in split_row(line)]
    return bool(cells) and all(DELIM_CELL_RE.match(c) for c in cells)


def strip_container(line: str) -> str:
    """Remove quote markers, list markers and indentation in front of a table row."""
    while True:
        m = CONTAINER_PREFIX_RE.match(line)
        if not m:
            return line.strip()
        line = line[m.end():]


# --------------------------------------------------------------------- the extractor

class _Extractor:
    def __init__(self, parser: Any, text: str):
        self.parser = parser
        self.lines = split_lines(text)
        self.text = text
        self.doc = ParsedDoc()
        self.used: set[str] = set()
        self.refs: dict[str, Any] = {}
        self.max_level = 0
        self.problems = 0  # unsupported link-like items seen (listed up to MAX_LISTED_PER_FILE)
        self.table_findings = 0

    def problem(self, item: LinkItem) -> None:
        self.problems += 1
        if self.problems <= MAX_LISTED_PER_FILE:
            self.doc.links.append(item)

    def run(self) -> ParsedDoc:
        env: dict[str, Any] = {}
        tokens = self.parser.parse(self.text, env)
        self.refs = env.get("references", {})
        line = 1
        for i, tok in enumerate(tokens):
            self.max_level = max(self.max_level, tok.level)
            if tok.map:
                line = tok.map[0] + 1
            kind = tok.type
            if kind == "inline":
                self.inline(tok, line, tokens[i - 1].type if i else "")
            elif kind == "html_block":
                self.html_block(tok, line)
            elif kind == "fence":
                self.fence(tok, line)
            elif kind == "code_block":
                self.code_block(tok, line)
            elif kind == "table_open":
                self.table(tokens, i)
        self.doc.slugs = dedupe_slugs(self.doc.slugs)
        for key, ref in self.refs.items():  # definitions that no link uses still name a target
            if not key.startswith("^") and key not in self.used:
                self.doc.links.append(LinkItem((ref.get("map") or [0])[0] + 1, "definition", ref["href"]))
        if self.problems > MAX_LISTED_PER_FILE:
            self.doc.links.append(LinkItem(
                0, "inline", None, "unparsed_link_items_truncated",
                f"{self.problems - MAX_LISTED_PER_FILE} more unparsed link-like items in this file are not listed"))
        if self.table_findings > MAX_LISTED_PER_FILE:
            self.doc.notes.append((0, "table_findings_truncated",
                                   f"{self.table_findings - MAX_LISTED_PER_FILE} more table findings in this file are not listed"))
        if self.max_level >= MAX_NESTING - 2:
            self.doc.notes.append((0, "nesting_limit_reached",
                                   f"nesting reaches the parser limit ({MAX_NESTING}); content beyond it is dropped by the parser"))
        return self.doc

    # ---- inline content: links, images, heading text, leftovers the parser left as text

    def inline(self, tok: Any, line: int, previous: str) -> None:
        if tok.children is None:
            return
        if previous == "heading_open":
            self.doc.slugs.append(github_slug(heading_text(tok.children)))
        flat = self.walk(tok.children, line)
        if previous == "paragraph_open":
            self.not_a_table(flat, line)

    def walk(self, children: list[Any], base: int) -> str:
        """Collect links of one inline run and return its text with placeholders for non-text tokens."""
        parts: list[str] = []
        line = base
        for child in children:
            self.max_level = max(self.max_level, child.level)
            kind = child.type
            if kind == "text":
                parts.append(child.content)
            elif kind == "text_special":
                parts.append(ESCAPED)
            elif kind in ("softbreak", "hardbreak"):
                parts.append("\n")
                line += 1
            else:
                parts.append(OTHER)
                if kind == "link_open":
                    self.link(child, line, "inline")
                elif kind == "image":
                    self.link(child, line, "image")
                    if child.children:
                        self.walk(child.children, line)
                elif kind == "html_inline":
                    self.html(child.content, line)
                    line += child.content.count("\n")
        flat = "".join(parts)
        self.leftovers(flat, base)
        return flat

    def link(self, tok: Any, line: int, kind: str) -> None:
        label = tok.meta.get("label") if tok.meta else None
        if label and label.startswith("^"):
            return  # a footnote reference, not a link
        attr = "src" if kind == "image" else "href"
        dest = tok.attrs.get(attr, "")
        if label:
            self.used.add(label)
            kind = "reference_image" if kind == "image" else "reference"
        elif tok.markup == "autolink":
            kind = "autolink"
        self.doc.links.append(LinkItem(line, kind, str(dest)))

    def leftovers(self, flat: str, base: int) -> None:
        """Link-like text the parser did not turn into a link: report it, never ignore it."""
        breaks = [i for i, ch in enumerate(flat) if ch == "\n"]

        def line_at(pos: int) -> int:
            return base + bisect.bisect_left(breaks, pos)

        first_bracket = flat.find("[")
        for m in re.finditer(r"\]\(", flat):
            if first_bracket < 0 or m.start() < first_bracket:
                continue  # no literal opening bracket before it (an escaped `\[` is plain text)
            self.problem(LinkItem(
                line_at(m.start()), "inline", None, "unparseable_link_destination",
                "the parser did not accept this inline link (for example a space in the destination)"))
        for m in REFERENCE_ATTEMPT_RE.finditer(flat):
            label = m.group(2) if m.group(2) else m.group(1)
            if not label.strip():
                continue
            at = line_at(m.start())
            if any(c in label for c in MARKER_CHARS):
                self.problem(LinkItem(
                    at, "reference", None, "reference_label_not_checked",
                    "reference label contains escapes, entities or markup and was not matched"))
                continue
            key = _normalize_reference(label)
            if key in self.refs:
                self.problem(LinkItem(
                    at, "reference", None, "reference_not_resolved",
                    f"label [{key}] is defined but the parser did not resolve this reference"))
            else:
                self.problem(LinkItem(
                    at, "reference", None, "undefined_reference", f"undefined reference label [{label.strip()[:100]}]"))
        for m in DEFINITION_LIKE_RE.finditer(flat):
            self.problem(LinkItem(
                line_at(m.start()), "definition", None, "unparsed_reference_definition",
                "line looks like a reference definition but the parser kept it as text"))

    def html(self, content: str, line: int, block: bool = False) -> None:
        if HTML_ANCHOR_RE.search(content):
            self.doc.html_anchor = True
        if HTML_TABLE_RE.search(content):
            self.doc.html_tables.append(line)
        for m in HTML_LINK_RE.finditer(content):
            value = next((g for g in m.groups() if g is not None), "")
            at = line + content.count("\n", 0, m.start())
            if SCHEME_RE.match(value) or value.startswith("//"):
                self.doc.links.append(LinkItem(at, "html", value))  # external: counted, never fetched
            else:
                self.problem(LinkItem(at, "html", None, "html_link", "raw HTML link or image tag"))
        if block:
            for m in re.finditer(r"\]\(", content):
                self.problem(LinkItem(
                    line + content.count("\n", 0, m.start()), "inline", None, "link_text_in_html_block",
                    "Markdown link syntax inside an HTML block is not rendered as a link"))

    def html_block(self, tok: Any, line: int) -> None:
        content = tok.content
        if content.lstrip().startswith("<!--") and "-->" not in content:
            self.doc.notes.append((line, "unterminated_html_comment",
                                   "HTML comment is never closed; the rest of its container is not scanned"))
        if RAW_TEXT_BLOCK_RE.match(content):
            return  # comments, <pre>, <script>, <style>, <textarea>: literal text, not links
        self.html(content, line, block=True)

    def fence(self, tok: Any, line: int) -> None:
        end = (tok.map or [0, 0])[1]
        last = self.lines[end - 1] if 0 < end <= len(self.lines) else ""
        marker = tok.markup
        closed = end - (tok.map or [0, 0])[0] >= 2 and re.fullmatch(
            r"[ \t>]*" + re.escape(marker[:1]) + "{" + str(len(marker)) + r",}[ \t]*", last)
        if not closed:
            self.doc.notes.append((line, "unterminated_fence",
                                   "code fence is never closed; the rest of its container is code and is not scanned"))

    def code_block(self, tok: Any, line: int) -> None:
        # a footnote's indented continuation paragraph is parsed as indented code: its links are not
        # read, so say so whenever the file has footnotes and such a block holds link-like syntax
        if "[" in tok.content and FOOTNOTE_DEFINITION_RE.search(self.text):
            self.doc.link_notes.append((line, "footnote_continuation_not_scanned",
                                        "indented block in a file with footnotes may be a footnote continuation; its links are not checked"))

    # ---- tables

    def table(self, tokens: list[Any], i: int) -> None:
        start = (tokens[i].map or [0, 0])[0]
        if start + 1 >= len(self.lines):
            return
        header = split_row(strip_container(self.lines[start]))
        delim_line = strip_container(self.lines[start + 1])
        width = len(split_row(delim_line))
        result = TableResult(start + 1, "table")
        if not is_delimiter_row(delim_line):
            self.doc.notes.append((start + 1, "table_rows_not_recounted",
                                   "table rows could not be re-read from the source; cell counts were not compared"))
            self.doc.tables.append(result)
            return
        if len(header) != width:
            result.verdict = "not_a_table"
            result.findings.append((start + 1, "header_delimiter_mismatch",
                                    f"header has {len(header)} cells, delimiter row has {width}: not a table in GFM"))
            self.doc.tables.append(result)
            return
        for tok in tokens[i + 1:]:
            if tok.type == "table_close":
                break
            if tok.type == "tr_open" and tok.map and tok.map[0] > start + 1:
                cells = len(split_row(strip_container(self.lines[tok.map[0]])))
                if cells != width:
                    self.table_findings += 1
                    if self.table_findings <= MAX_LISTED_PER_FILE:
                        result.findings.append((
                            tok.map[0] + 1, "body_row_cell_mismatch",
                            f"row has {cells} cells, header has {width} (tolerated by GFM, flagged as a structure defect)"))
        self.doc.tables.append(result)

    def not_a_table(self, flat: str, base: int) -> None:
        """A paragraph with a delimiter-like line under another line: a table the parser rejected."""
        rows = flat.split("\n")
        for idx in range(1, len(rows)):
            if is_delimiter_row(rows[idx].strip()):
                header = split_row(rows[idx - 1].strip())
                width = len(split_row(rows[idx].strip()))
                self.doc.tables.append(TableResult(base + idx - 1, "not_a_table", [(
                    base + idx - 1, "header_delimiter_mismatch",
                    f"header has {len(header)} cells, delimiter row has {width}: not a table in GFM")]))


def _normalize_reference(label: str) -> str:
    from markdown_it.common.utils import normalizeReference
    return normalizeReference(label)


# ------------------------------------------------------------------------- headings

def heading_text(children: list[Any]) -> str:
    """Rendered text of a heading: text, escapes, entities and code, without markup."""
    out: list[str] = []
    for child in children:
        if child.type in ("text", "text_special", "code_inline"):
            out.append(child.content)
        elif child.type == "image" and child.children:
            out.append(heading_text(child.children))
        elif child.type in ("softbreak", "hardbreak"):
            out.append(" ")
    return "".join(out)[:HEADING_TEXT_CAP].strip()


def github_slug(rendered: str) -> str:
    import unicodedata
    kept = "".join(
        ch for ch in rendered.lower()
        if ch.isalnum() or ch in " -_" or unicodedata.category(ch).startswith("M")
    )
    return kept.replace(" ", "-")


def dedupe_slugs(bases: list[str]) -> list[str]:
    """GitHub's duplicate rule: -1, -2, ... counter that also skips literal headings that already use the slug."""
    used: set[str] = set()
    counters: dict[str, int] = {}
    slugs: list[str] = []
    for base in bases:
        slug, n = base, counters.get(base, 0)
        while slug in used:
            n += 1
            slug = f"{base}-{n}"
        counters[base] = n
        used.add(slug)
        slugs.append(slug)
    return slugs
