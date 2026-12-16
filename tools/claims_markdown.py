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
- Footnote definitions. `[^1]: text` is a reference definition in CommonMark and would
  swallow the line, links included; the block "reference" rule is wrapped so that a line
  starting with `[^` stays a paragraph and its links are checked.
- Table shapes that render as text (delimiter row in an HTML block, orphan or malformed
  delimiter rows), reported as unsupported.
- Constructs the parser silently swallows: fences, comments and raw-text HTML blocks
  that are never closed, nesting beyond the parser's limit, and footnote continuation
  paragraphs.
- Listings are capped per file; the cap shortens what is listed, never the defect count.

Line numbers come from the parser's block `map` plus the line breaks inside the
paragraph, so they are exact for ordinary text; for a link inside a code span that
wraps lines the block's start line is the worst case.

The checked repository is only ever read through git objects and is never added to the
import path by this code. Python can still import from it when the tool is started with
PYTHONPATH containing "." or an empty element, or with `-m` from inside the checkout;
run it as `python -I tools/reproduce_claims.py`.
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
MAX_LISTED_PER_FILE = 200  # unparsed-link fragments and table findings listed per file; the rest is summarised

# placeholders used when the text tokens of one inline run are joined into a string
ESCAPED, OTHER = "\x00", "\x01"
MARKER_CHARS = ESCAPED + OTHER

SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]+:")
# an <a ...> or <img ...> tag: quoted attribute values may contain ">" (bounded: no unbounded rescans)
HTML_TAG_RE = re.compile(r"<(a|img)\b((?:\"[^\"]*\"|'[^']*'|[^>\"']){0,1500})>", re.I)
HTML_ATTR_RE = re.compile(r"([^\s\"'<>/=]+)(?:\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'=<>`]+)))?")
HTML_ANCHOR_RE = re.compile(r"<[a-zA-Z](?:\"[^\"]*\"|'[^']*'|[^>\"']){0,1500}?(?<![\w:-])(?:id|name)\s*=", re.I)
HTML_HEADING_RE = re.compile(r"<h[1-6]\b", re.I)  # GitHub gives these an anchor too
HTML_TABLE_RE = re.compile(r"<table\b", re.I)
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
RAW_TEXT_OPEN_RE = re.compile(r"^\s*<(pre|script|style|textarea)(?=[\s>]|$)", re.I)
OTHER_SPECIAL_BLOCK_RE = re.compile(r"^\s*(?:<!|<\?)")
# one level of nested brackets is allowed inside the first label: [[1]][ref], [a [b] c][ref]
REFERENCE_ATTEMPT_RE = re.compile(r"\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\[([^\[\]]*)\]")
DEFINITION_LIKE_RE = re.compile(r"^[ \t]*\[(?!\^)[^\[\]" + MARKER_CHARS + r"]+\]:", re.M)
LOOSE_DELIMITER_RE = re.compile(r"^[ \t]*[|:\- \t]*-[|:\- \t]*$")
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
    footnote_notes: list[tuple[int, str, str]] = field(default_factory=list)  # both commands, not anchors
    table_notes: list[tuple[int, str, str]] = field(default_factory=list)  # md-tables only
    hidden_link_defects: int = 0  # defects found but not listed (per-file listing cap); still counted
    hidden_table_defects: int = 0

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
    except (ImportError, SystemExit) as exc:  # a broken package may even call sys.exit
        raise Prerequisite("markdown_parser_missing") from exc
    parser = MarkdownIt("commonmark", {"maxNesting": MAX_NESTING, "store_labels": True})
    parser.enable("table")
    _skip_footnote_definitions(parser)
    parser.disable("text_join")  # keeps escapes and entities as separate tokens
    parser.validateLink = lambda url: True  # never drop a link because of its scheme
    parser.normalizeLink = lambda url: url  # destinations stay as written (after unescaping)
    return parser, str(getattr(markdown_it, "__version__", "unknown"))


def _skip_footnote_definitions(parser: Any) -> None:
    """CommonMark reads `[^1]: text` as a link reference definition and consumes the whole
    line, links included. Footnotes are not part of CommonMark, so a line that starts with
    `[^` is left to the paragraph rule instead; its inline links are then checked."""
    original = parser.block.ruler.__rules__[parser.block.ruler.__find__("reference")].fn

    def reference(state: Any, start_line: int, end_line: int, silent: bool) -> bool:
        pos = state.bMarks[start_line] + state.tShift[start_line]
        if state.src.startswith("[^", pos):
            return False
        return original(state, start_line, end_line, silent)

    parser.block.ruler.at("reference", reference, {"alt": []})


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
        self.unsupported_seen = 0  # unsupported link-like items (listed up to MAX_LISTED_PER_FILE)
        self.defects_seen = 0  # undefined references (listed up to MAX_LISTED_PER_FILE, always counted)
        self.table_findings = 0
        self.notes_seen = 0
        self.has_footnotes = FOOTNOTE_DEFINITION_RE.search(text) is not None  # once per file
        self.footnote_noted = False

    def problem(self, item: LinkItem) -> None:
        if item.problem == "undefined_reference":  # a defect: shorten the listing, never the count
            self.defects_seen += 1
            if self.defects_seen <= MAX_LISTED_PER_FILE:
                self.doc.links.append(item)
            else:
                self.doc.hidden_link_defects += 1
            return
        self.unsupported_seen += 1
        if self.unsupported_seen <= MAX_LISTED_PER_FILE:
            self.doc.links.append(item)

    def note(self, line: int, reason: str, detail: str, table: bool = False) -> None:
        self.notes_seen += 1
        if self.notes_seen <= MAX_LISTED_PER_FILE:
            (self.doc.table_notes if table else self.doc.notes).append((line, reason, detail))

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
        if self.unsupported_seen > MAX_LISTED_PER_FILE:
            self.doc.links.append(LinkItem(
                0, "inline", None, "unparsed_link_items_truncated",
                f"{self.unsupported_seen - MAX_LISTED_PER_FILE} more unparsed link-like items in this file are not listed"))
        if self.notes_seen > MAX_LISTED_PER_FILE:
            self.doc.notes.append((0, "notes_truncated", f"{self.notes_seen - MAX_LISTED_PER_FILE} more notes in this file are not listed"))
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
            if m.group(1).startswith("^") or m.group(2).startswith("^"):
                continue  # footnote references such as Claim[^1][^2] or [text][^1]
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
        for m in HTML_COMMENT_RE.finditer(content):  # closed comments are not content; keep line breaks
            content = content[:m.start()] + re.sub(r"[^\n]", " ", m.group(0)) + content[m.end():]
        if HTML_ANCHOR_RE.search(content) or HTML_HEADING_RE.search(content):
            self.doc.html_anchor = True
        if HTML_TABLE_RE.search(content):
            self.doc.html_tables.append(line)
        for tag in HTML_TAG_RE.finditer(content):
            at = line + content.count("\n", 0, tag.start())
            for attr in HTML_ATTR_RE.finditer(tag.group(2)):
                name = attr.group(1).lower()
                if name != ("href" if tag.group(1).lower() == "a" else "src"):
                    continue
                value = next((g for g in attr.groups()[1:] if g is not None), "")
                if SCHEME_RE.match(value) or value.startswith("//"):
                    self.doc.links.append(LinkItem(at, "html", value))  # external: counted, never fetched
                else:
                    self.problem(LinkItem(at, "html", None, "html_link", "raw HTML link or image tag"))
                break
        if block:
            for m in re.finditer(r"\]\(", content):
                self.problem(LinkItem(
                    line + content.count("\n", 0, m.start()), "inline", None, "link_text_in_html_block",
                    "Markdown link syntax inside an HTML block is not rendered as a link"))
            for idx, row in enumerate(content.split("\n")):
                if is_delimiter_row(row.strip()):
                    self.note(line + idx, "table_in_html_block",
                              "a table delimiter row inside an HTML block: the table is not rendered and not checked", table=True)
                    break

    def html_block(self, tok: Any, line: int) -> None:
        content = tok.content
        if content.lstrip().startswith("<!--") and "-->" not in content:
            self.note(line, "unterminated_html_comment",
                      "HTML comment is never closed; the rest of its container is not scanned")
        remainder = HTML_COMMENT_RE.sub(" ", content)
        raw = RAW_TEXT_OPEN_RE.match(remainder)
        if raw:  # literal text until the closing tag, like code
            if not re.search(rf"</{raw.group(1)}\s*>", remainder, re.I):
                self.note(line, "unterminated_html_raw_block",
                          f"<{raw.group(1).lower()}> is never closed; the rest of its container is not scanned")
            return
        if OTHER_SPECIAL_BLOCK_RE.match(remainder):
            return  # declarations and processing instructions
        self.html(content, line, block=True)

    def fence(self, tok: Any, line: int) -> None:
        start, end = (tok.map or [0, 0])
        last = self.lines[end - 1] if 0 < end <= len(self.lines) else ""
        marker = tok.markup
        closed = end - start >= 2 and re.fullmatch(
            r"[ \t>]*" + re.escape(marker[:1]) + "{" + str(len(marker)) + r",}[ \t]*", last)
        if not closed:
            self.note(line, "unterminated_fence",
                      "code fence is never closed; the rest of its container is code and is not scanned")

    def code_block(self, tok: Any, line: int) -> None:
        # a footnote's indented continuation paragraph is parsed as indented code: its links and
        # tables are not read, so say so (once per file) when the file has footnotes and such a
        # block holds link-like or table-like syntax
        if self.has_footnotes and not self.footnote_noted and ("[" in tok.content or "|" in tok.content):
            self.footnote_noted = True
            self.doc.footnote_notes.append((line, "footnote_continuation_not_scanned",
                                            "indented block in a file with footnotes may be a footnote continuation; its links and tables are not checked"))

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
            self.note(start + 1, "table_rows_not_recounted",
                      "table rows could not be re-read from the source; cell counts were not compared")
            self.doc.tables.append(result)
            return
        if len(header) != width:
            result.verdict = "not_a_table"
            result.findings.append((start + 1, "header_delimiter_mismatch",
                                    f"header has {len(header)} cells, delimiter row has {width}: not a table in GFM"))
            self.doc.tables.append(result)
            return
        for j in range(i + 1, len(tokens)):
            tok = tokens[j]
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
                    else:
                        self.doc.hidden_table_defects += 1
        self.doc.tables.append(result)

    def not_a_table(self, flat: str, base: int) -> None:
        """Paragraphs that look like a table the parser rejected or only half-saw."""
        rows = flat.split("\n")
        for idx, row in enumerate(rows):
            text = row.strip()
            if is_delimiter_row(text):
                if idx == 0:
                    self.note(base, "orphan_delimiter_row",
                              "a table delimiter row starts a paragraph (a blank line between header and delimiter?)", table=True)
                    continue
                header = split_row(rows[idx - 1].strip())
                width = len(split_row(text))
                self.doc.tables.append(TableResult(base + idx - 1, "not_a_table", [(
                    base + idx - 1, "header_delimiter_mismatch",
                    f"header has {len(header)} cells, delimiter row has {width}: not a table in GFM")]))
            elif "|" in text and LOOSE_DELIMITER_RE.match(text):
                self.note(base + idx, "malformed_delimiter_row",
                          "line looks like a table delimiter row but is not a valid one", table=True)


def _normalize_reference(label: str) -> str:
    from markdown_it.common.utils import normalizeReference
    return normalizeReference(label)


# ------------------------------------------------------------------------- headings

def heading_text(children: list[Any]) -> str:
    """Text of a heading as GitHub slugs it: text, escapes, entities and code. Images and raw HTML
    contribute nothing (not even their alt text), line breaks are dropped, and the result is not stripped, so
    `# ![Logo](l.png) Project` is `-project`."""
    out: list[str] = []
    for child in children:
        if child.type in ("text", "text_special", "code_inline"):
            out.append(child.content)
    return "".join(out)


def github_slug(rendered: str) -> str:
    """Keeps letters, marks, decimal digits, letter numbers, connector punctuation, joiners,
    spaces and hyphens. Other number characters, such as a subscript two or a half, are dropped."""
    import unicodedata
    kept = "".join(
        ch for ch in rendered.lower()
        if ch in " -\u200c\u200d" or unicodedata.category(ch)[0] in "LM" or unicodedata.category(ch) in ("Nd", "Nl", "Pc")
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
