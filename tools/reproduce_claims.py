#!/usr/bin/env python3
"""Independently reproduce low-cost author validation claims (issue #14, PR 1).

Three read-only subcommands that re-run, from pinned git objects, the checks an
author most often claims in a documentation PR:

  md-links    Markdown links and images (file targets, ATX heading anchors)
  md-tables   GFM table structure
  diff-check  `git diff --check` for the PR range, from git objects

Usage:
  reproduce_claims.py <subcommand> --repository LABEL --base REV --head REV
      [--repo DIR] [--paths GLOB ...] [--claimed CATEGORY=N ...] [--json]

Safety: Python standard library plus the git binary, fixed argv lists, no shell. The
tool itself writes nothing and opens no network connection; git is resolved to an
absolute path outside the repository, replacement objects, lazy fetching and every
network protocol are disabled, and partial clones are refused. Content is read from
git objects at --head; the tool does not read the working tree. --repository is a required label (for example owner/name)
and is never derived from the local path. Records contain no raw git stderr, no
tracebacks and no local paths.

Exit codes: 0 clean and the population is non-empty; 1 defects found;
2 prerequisite or usage problem (stable code in `missing_prerequisite`);
3 empty or vacuous population (nothing was actually checked).

What a record is: an evidence record (`claim-check-evidence/v1`, schema
.agents/schemas/claim-check-evidence.v1.schema.json) is evidence of a run only if
this tool really ran. The tool cannot prove that, and the record's
`record_sha256` is a digest of its own canonical JSON, not a signature. A clean
record means the checked population had no defects; it does not mean the PR is
correct.

Mapping from this record to the PR 2 stage-ledger `evidence` object (frozen here
so the two PRs agree; the ledger itself is NOT part of this change):
  record.tool             -> evidence.tool
  record.tool_versions    -> evidence.tool_versions
  record.exit_status      -> evidence.exit_status
  record.observed_result  -> evidence.observed_result
  record.ran_in           -> evidence.ran_in (repository, base_revision, head_revision;
                             merge_base is extra)
  record.population       -> evidence.population (unit, count, files; by_category,
                             total_found, changed_files are extra)
  record.changed_subset   -> evidence.changed_subset (null for diff-check)
  record.check_config     -> evidence.check_config (scope, --paths, unmatched globs,
                             pinned whitespace rules, attribute overrides, whether
                             the PR changed the attributes file, and the informational
                             masked_link_like / masked_table_like counters)
  record.defect_count     -> evidence.defect_count
  record.unsupported_count-> evidence.unsupported_count
  record.record_sha256    -> evidence.record_sha256
  the full record JSON    -> the artifact that evidence.record_ref points to
  record.claimed_comparison -> compared with the ledger claim's claimed_population

Scope and limits (documented, not hidden):
- md-links and md-tables examine ALL Markdown files (*.md) at --head (or those
  matching --paths, fnmatch semantics; a glob that matches nothing is reported); the
  PR's changed files are reported as a separate subset in `changed_subset`.
- External URLs (any scheme, including mailto) are counted but never fetched, so
  they are not part of the validated population. Bare URLs in text (no link syntax)
  are not counted at all.
- Unsupported syntax is reported in `unsupported`, never counted as validated:
  raw HTML links/tables, `<pre>`/`<script>`/`<style>`/`<textarea>` blocks, tables in
  list items or blockquotes, fragments on non-Markdown/symlink/submodule targets,
  files over 1 MB or not UTF-8, and any code fence or HTML comment still open at the
  end of a file. NOT detected (still silently parsed or skipped): links inside
  other HTML blocks that have no blank line (for example `<details>` content),
  indented-code and lazy-continuation corner cases, and anything the block scanner
  mis-classifies; it is a bounded scanner, not a full CommonMark parser.
- Anchors are checked against ATX headings (GitHub slug rule; headings in lists
  and quotes count). Setext headings and raw HTML anchors are unsupported: an anchor
  that is not found in a file that uses them is reported as unsupported, not as a
  defect. `#top` is accepted.
- A link that differs from a tree path only by letter case is a `case_mismatch`
  warning (it fails on case-sensitive file systems) and is not a defect.
- diff-check reads attributes from --head (`git --attr-source`) for every call, pins
  core.whitespace, and ignores local and global git configuration. Attributes
  COMMITTED in the PR still apply, so a PR can switch off its own check
  (`-whitespace`, `conflict-marker-size`, `-diff`, macros); the record lists every such
  override (`check_config.attribute_overrides`, warnings), says whether the PR changed
  the attributes file, and a `-diff` text file is reported as not checked (never as
  binary). Git still reads `.git/info/attributes` and gives it precedence; a non-empty
  file makes the run exit 2 (`local_attributes_present`) rather than hide errors.
  Submodule and symlink entries are unsupported; the population is added text lines
  (renames detected, so a pure rename adds none). The `git diff --check` output is
  parsed against the PR's known paths and the run fails closed (exit 2,
  `check_output_unparsed`) when git's exit status and the parsed findings disagree.
"""
from __future__ import annotations

import argparse
import bisect
import fnmatch
import html
import json
import posixpath
import re
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import unquote

if __package__ in (None, ""):  # run as a script: make `tools` importable
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import claims_evidence as ce  # noqa: E402
from tools.claims_evidence import (  # noqa: E402
    EXIT_DEFECTS, EXIT_EMPTY, EXIT_OK, EXIT_PREREQUISITE, SYMLINK_MODE, SUBMODULE_MODE,
    Context, Prerequisite,
)

LINK_VALIDATED = ("file_target", "anchor", "image", "case_mismatch", "undefined_reference")
LINK_CATEGORIES = (*LINK_VALIDATED, "external_not_fetched", "unsupported")
TABLE_VALIDATED = ("table", "not_a_table")
TABLE_CATEGORIES = (*TABLE_VALIDATED, "unsupported")
DIFF_CATEGORIES = ("added_line", "file", "unsupported")

# --------------------------------------------------------------------------- tally


class Tally:
    """Counts per category for all examined files and for the changed-file subset."""

    def __init__(self, categories: tuple[str, ...], validated: tuple[str, ...], changed: set[str],
                 non_additive: tuple[str, ...] = ()):
        self.categories, self.validated, self.changed = categories, validated, changed
        self.non_additive = non_additive  # categories that describe the same items, not extra ones
        self.all: Counter[str] = Counter()
        self.sub: Counter[str] = Counter()
        self.findings: list[dict[str, Any]] = []
        self.unsupported: list[dict[str, Any]] = []
        self.masked: Counter[str] = Counter()  # informational: link/table-like text in masked regions

    def count(self, file: str, category: str, n: int = 1) -> None:
        self.all[category] += n
        if file in self.changed:
            self.sub[category] += n

    def finding(self, file: str, line: int, severity: str, rule: str, category: str, detail: str) -> None:
        self.findings.append({
            "rule": rule, "severity": severity, "file": file, "line": line,
            "category": category, "detail": detail, "changed_file": file in self.changed,
        })

    def unsupported_item(self, file: str, line: int, reason: str, detail: str) -> None:
        self.count(file, "unsupported")
        self.unsupported.append({
            "reason": reason, "file": file, "line": line, "detail": detail,
            "changed_file": file in self.changed,
        })

    def by_category(self, counter: Counter[str]) -> dict[str, int]:
        return {c: counter.get(c, 0) for c in self.categories}

    def validated_count(self, counter: Counter[str]) -> int:
        return sum(counter.get(c, 0) for c in self.validated)

    def total_found(self, counter: Counter[str]) -> int:
        return sum(counter.get(c, 0) for c in self.categories if c not in self.non_additive)


def apply_tally(record: dict[str, Any], tally: Tally, unit: str, files: list[str]) -> None:
    changed_files = sorted(set(files) & tally.changed)
    record["findings"] = tally.findings
    record["unsupported"] = tally.unsupported
    record["population"] = {
        "unit": unit,
        "count": tally.validated_count(tally.all),
        "total_found": tally.total_found(tally.all),
        "by_category": tally.by_category(tally.all),
        "files": sorted(files),
        "changed_files": changed_files,
    }
    record["changed_subset"] = {
        "count": tally.validated_count(tally.sub),
        "total_found": tally.total_found(tally.sub),
        "by_category": tally.by_category(tally.sub),
        "defect_count": sum(1 for f in tally.findings if f["severity"] == "defect" and f["changed_file"]),
        "warning_count": sum(1 for f in tally.findings if f["severity"] == "warning" and f["changed_file"]),
        "unsupported_count": sum(1 for u in tally.unsupported if u["changed_file"]),
        "files": changed_files,
    }


# ------------------------------------------------------------------ block-level scan

MAX_FILE_BYTES = 300_000  # larger Markdown files are reported as unsupported, not scanned
MAX_PART = 2000  # longest link destination or title that is parsed
MAX_NESTING = 100  # deepest list nesting that is parsed
SCAN_BUDGET = 1_500_000  # inline-parse steps allowed per file before it is reported unsupported
HEADING_CAP = 1000  # longest heading text rendered for a slug

FENCE_OPEN_RE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
FENCE_CLOSE_RE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})[ \t]*$")
QUOTE_PREFIX_RE = re.compile(r"^ {0,3}>[ \t]?")
LIST_MARKER_RE = re.compile(r"^( {0,3})([-*+]|\d{1,9}[.)])([ \t]+|$)")
HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*))?$")
THEMATIC_RE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
SETEXT_RE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
HTML_ANCHOR_RE = re.compile(r"<[a-zA-Z][^>]{0,300}?\b(?:id|name)\s*=", re.I)
BLOCK_COMMENT_RE = re.compile(r"^ {0,3}<!--")
RAW_HTML_OPEN_RE = re.compile(r"^ {0,3}<(pre|script|style|textarea)(?=[\s>]|$)", re.I)
RAW_HTML_CLOSE = {n: re.compile(rf"</{n}\s*>", re.I) for n in ("pre", "script", "style", "textarea")}


@dataclass
class LineInfo:
    masked: str  # content relative to its containers (quote and list markers removed); code blanked
    in_list: bool
    quote: bool
    indent: int
    starts_block: bool = False  # inline constructs (code spans, comments, links) cannot cross into this line


@dataclass
class BlockScan:
    infos: list[LineInfo]
    notes: list[tuple[int, str, str]]  # (line, reason, detail) for unsupported constructs
    masked_link_like: int = 0  # "](" inside regions treated as code or comments (informational)
    masked_table_like: int = 0  # table delimiter rows inside regions treated as code or comments


def split_lines(text: str) -> list[str]:
    return re.split(r"\r\n|\n|\r", text.lstrip("\ufeff"))


def leading_width(line: str) -> int:
    width = 0
    for ch in line:
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += 4 - width % 4
        else:
            break
    return width


def strip_quotes(line: str) -> tuple[str, int]:
    depth = 0
    while True:
        m = QUOTE_PREFIX_RE.match(line)
        if not m:
            return line, depth
        line, depth = line[m.end():], depth + 1


def starts_block(rest: str) -> bool:
    return bool(HEADING_RE.match(rest) or FENCE_OPEN_RE.match(rest) or THEMATIC_RE.match(rest)
                or QUOTE_PREFIX_RE.match(rest) or LIST_MARKER_RE.match(rest))


def scan_blocks(lines: list[str]) -> BlockScan:
    """Container-aware block pass: blank fenced code, indented code, raw HTML blocks and
    block-level comments, and strip quote and list markers so that every remaining line is
    expressed relative to its container. A fence, comment or raw HTML block ends with its
    container; anything still open at the end of the file is reported in `notes` instead of
    silently hiding the rest. `masked_link_like` and `masked_table_like` count link-like
    text and table delimiter rows that sit in regions treated as code or comments, so a
    scanner mistake leaves a trace."""
    infos: list[LineInfo] = []
    notes: list[tuple[int, str, str]] = []
    scan = BlockScan(infos, notes)
    fence: dict[str, Any] | None = None
    raw_html: dict[str, Any] | None = None
    comment: dict[str, Any] | None = None
    stack: list[int] = []  # content indent (in post-quote coordinates) of each open list item
    para_open = False
    too_deep_noted = False
    block_ended = False  # previous line was a heading, thematic break or table-like row

    def masked(n_line: int, text: str, in_list: bool, q: int, rel: int = 0) -> None:
        scan.masked_link_like += text.count("](")
        scan.masked_table_like += 1 if is_delimiter_row(text.strip()) else 0
        infos.append(LineInfo("", in_list, q > 0, rel, True))

    for n, raw in enumerate(lines, 1):
        rest, q = strip_quotes(raw)
        rest = rest.expandtabs(4)  # columns, not characters, so slices and indents agree
        text = rest.strip()
        ind = leading_width(rest)
        if fence is not None and (q < fence["q"] or (text and ind < fence["indent"])):
            fence = None  # the container ended, so the fence ended with it
        if raw_html is not None and (q < raw_html["q"] or (text and ind < raw_html["indent"])):
            raw_html = None
        if comment is not None and (q < comment["q"] or (text and ind < comment["indent"])):
            comment = None
        if fence is not None:
            inner = rest[fence["indent"]:] if ind >= fence["indent"] else rest.lstrip()
            m = FENCE_CLOSE_RE.match(inner)
            if m and m["fence"][0] == fence["char"] and len(m["fence"]) >= fence["len"]:
                fence, para_open = None, False
                infos.append(LineInfo("", bool(stack), q > 0, 0, True))
            else:
                masked(n, inner, bool(stack), q)
            continue
        if raw_html is not None:
            if raw_html["close"].search(raw):
                raw_html = None
            masked(n, rest, bool(stack), q)
            continue
        if comment is not None:
            if "-->" in raw:
                comment = None
            masked(n, rest, bool(stack), q)
            continue
        prev_container = (infos[-1].in_list, infos[-1].quote) if infos else (False, False)
        popped = False
        if text:
            while stack and ind < stack[-1]:
                if para_open and not starts_block(rest):
                    break  # lazy paragraph continuation stays in the list item
                stack.pop()
                para_open = False
                popped = True
        base = stack[-1] if stack else 0
        cur = (rest[base:] if ind >= base else rest) if text else ""
        marker_here = False
        thematic = bool(text) and bool(THEMATIC_RE.match(cur))
        while text and not thematic:
            m = LIST_MARKER_RE.match(cur)
            if not m:
                break
            marker, ws = m.group(2), m.group(3)
            after = cur[m.end():]
            if para_open and (not after.strip() or (marker[0].isdigit() and marker[:-1] != "1")):
                break  # cannot interrupt a paragraph
            if len(stack) >= MAX_NESTING:
                if not too_deep_noted:
                    notes.append((n, "list_nesting_too_deep", f"list nesting deeper than {MAX_NESTING} is not parsed"))
                    too_deep_noted = True
                break
            consumed = len(m.group(1)) + len(marker)
            if not ws:
                spaces = 0
            elif not after.strip() or len(ws) > 4:
                spaces = 1
            else:
                spaces = len(ws)
            stack.append(base + consumed + spaces)
            base = stack[-1]
            cur = cur[consumed + spaces:]
            para_open = False
            marker_here = True
        if text:
            cur, q_in = strip_quotes(cur)
            q += q_in
        rel = leading_width(cur)
        ctext = cur.strip()
        in_list, quote = bool(stack), q > 0
        if not ctext:
            para_open = False
            infos.append(LineInfo("", in_list, quote, 0, True))
            continue
        if BLOCK_COMMENT_RE.match(cur):
            start = cur.index("<!--")
            if not (cur.startswith("<!-->", start) or cur.startswith("<!--->", start)) and "-->" not in cur[start + 4:]:
                comment = {"q": q, "indent": base, "line": n}
            para_open = False
            masked(n, cur, in_list, q, rel)
            continue
        m = RAW_HTML_OPEN_RE.match(cur)
        if m:
            closing = RAW_HTML_CLOSE[m.group(1).lower()]
            notes.append((n, "html_raw_block", f"<{m.group(1).lower()}> block content is not scanned"))
            if not closing.search(cur):
                raw_html = {"close": closing, "q": q, "indent": base, "line": n}
            para_open = False
            masked(n, cur, in_list, q, rel)
            continue
        if rel >= 4 and not para_open:
            masked(n, cur, in_list, q, rel)  # indented code block
            continue
        fm = FENCE_OPEN_RE.match(cur) if rel <= 3 else None
        if fm and not (fm["fence"][0] == "`" and "`" in fm["info"]):
            fence = {"char": fm["fence"][0], "len": len(fm["fence"]), "q": q, "indent": base, "line": n}
            para_open = False
            infos.append(LineInfo("", in_list, quote, rel, True))
            continue
        heading = bool(HEADING_RE.match(cur))
        para_open = not (heading or thematic or (para_open and SETEXT_RE.match(cur)))
        boundary = (marker_here or popped or heading or thematic or "|" in cur or block_ended
                    or prev_container != (in_list, quote))
        block_ended = heading or thematic or "|" in cur
        infos.append(LineInfo(cur, in_list, quote, rel, boundary))
    if fence is not None:
        notes.append((fence["line"], "unterminated_fence", "code fence is still open at the end of the file; its content is not scanned"))
    if comment is not None:
        notes.append((comment["line"], "unterminated_html_comment", "HTML comment is still open at the end of the file; the rest of the file is not scanned"))
    if raw_html is not None:
        notes.append((raw_html["line"], "unterminated_html_raw_block", "raw HTML block is still open at the end of the file"))
    return scan


def block_mask(lines: list[str]) -> list[LineInfo]:
    return scan_blocks(lines).infos


def mask_inline(text: str, hard: frozenset[int] | set[int] = frozenset(), stats: dict[str, int] | None = None) -> str:
    """Blank inline code spans and inline HTML comments, in one left-to-right pass.

    `hard` holds newline positions that start a new block (list item, heading, table
    row, container change): nothing inline crosses them.

    A backslash escapes the next character outside code spans; a span or comment never
    crosses a blank line; a comment opener inside a code span is not a comment. Linear
    apart from bisect lookups.
    """
    n = len(text)
    out = list(text)
    boundaries = sorted({m.start() for m in re.finditer(r"\n[ \t]*(?=\n|\Z)", text)} | set(hard))
    runs: dict[int, list[int]] = {}
    for m in re.finditer(r"`+", text):
        runs.setdefault(m.end() - m.start(), []).append(m.start())

    def boundary_between(lo: int, hi: int) -> bool:
        k = bisect.bisect_left(boundaries, lo)
        return k < len(boundaries) and boundaries[k] < hi

    def blank(lo: int, hi: int) -> None:
        if stats is not None:
            stats["masked_link_like"] = stats.get("masked_link_like", 0) + text.count("](", lo, hi)
        for p in range(lo, hi):
            if out[p] != "\n":
                out[p] = " "

    i = 0
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
        elif c == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            starts = runs.get(j - i, [])
            k = bisect.bisect_left(starts, j)
            if k < len(starts) and not boundary_between(j, starts[k]):
                end = starts[k] + (j - i)
                blank(i, end)
                i = end
            else:
                i = j
        elif c == "<" and (text.startswith("<!-->", i) or text.startswith("<!--->", i)):
            i += 5 if text.startswith("<!-->", i) else 6  # empty comments, closed immediately
        elif c == "<" and text.startswith("<!--", i):
            end = text.find("-->", i + 4)
            if end != -1 and not boundary_between(i, end):
                blank(i, end + 3)
                i = end + 3
            else:
                i += 1
        else:
            i += 1
    return "".join(out)


# ------------------------------------------------------------------------ headings

def render_heading_text(text: str) -> str:
    """Rendered text of an ATX heading, with code spans lifted out first so that their
    content (underscores, angle brackets) is not treated as emphasis or HTML."""
    text = text[:HEADING_CAP]
    lifted: list[str] = []

    def lift(m: re.Match[str]) -> str:
        lifted.append(m.group(2))
        return f"\ue000{len(lifted) - 1}\ue001"

    text = re.sub(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", lift, text)
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\[[^\]]*\]", r"\1", text)
    text = re.sub(r"</?[A-Za-z][^>]*>", "", text)
    text = re.sub(r"(\*\*|\*|~~)", "", text)
    text = re.sub(r"(?<![\w])_+([^_]+?)_+(?![\w])", r"\1", text)
    text = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", text)
    text = html.unescape(text).strip()
    return re.sub("\ue000(\\d+)\ue001", lambda m: lifted[int(m.group(1))], text)


def github_slug(rendered: str) -> str:
    kept = "".join(
        ch for ch in rendered.lower()
        if ch.isalnum() or ch in " -_" or unicodedata.category(ch).startswith("M")
    )
    return kept.replace(" ", "-")


def heading_slugs(infos: list[LineInfo]) -> list[str]:
    used: set[str] = set()
    counters: dict[str, int] = {}
    slugs: list[str] = []
    for info in infos:
        m = HEADING_RE.match(info.masked)
        if not m:
            continue
        body = re.sub(r"(^|[ \t]+)#+[ \t]*$", "", m.group(2) or "")
        base = github_slug(render_heading_text(body))
        slug, n = base, counters.get(base, 0)
        while slug in used:
            n += 1
            slug = f"{base}-{n}"
        counters[base] = n
        used.add(slug)
        slugs.append(slug)
    return slugs


def has_unsupported_anchor_syntax(infos: list[LineInfo]) -> bool:
    prev = ""
    for info in infos:
        line = info.masked
        if SETEXT_RE.match(line) and prev.strip() and not HEADING_RE.match(prev) \
                and not THEMATIC_RE.match(line) and "|" not in prev:
            return True
        if len(line) > HEADING_CAP and HEADING_RE.match(line):
            return True
        prev = line
    return bool(HTML_ANCHOR_RE.search("\n".join(i.masked for i in infos)))


# ----------------------------------------------------------------------- link parse

DEF_RE = re.compile(
    r"^ {0,3}\[(?P<label>(?:[^\]\\\[]|\\.)+)\]:[ \t]*(?P<dest><[^>\n]*>|\S+)(?P<rest>.*)$"
)
DEF_REST_RE = re.compile(r"(?:[ \t]+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?[ \t]*")
DEF_LABEL_ONLY_RE = re.compile(r"^ {0,3}\[(?P<label>(?:[^\]\\\[]|\\.)+)\]:[ \t]*$")
SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]+:")
AUTOLINK_RE = re.compile(r"<([A-Za-z][A-Za-z0-9+.\-]{1,31}:[^\s<>]*)>")
EMAIL_AUTOLINK_RE = re.compile(r"<([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+)>")
HTML_LINK_RE = re.compile(r"<(?:a|img)\s[^>]{0,500}?\b(?:href|src)\s*=", re.I)
LINE_ANCHOR_RE = re.compile(r"^L\d+(?:C\d+)?(?:-L\d+(?:C\d+)?)?$")


@dataclass
class LinkItem:
    line: int
    kind: str  # inline | image | autolink | reference | reference_image | definition | html
    dest: str | None  # raw destination, None when unsupported/undefined
    problem: str = ""  # undefined_reference | unparseable | html_link
    detail: str = ""


def normalize_label(label: str) -> str:
    return re.sub(r"\s+", " ", label.strip()).casefold()


def bracket_pairs(t: str, hard: frozenset[int] | set[int] = frozenset()) -> dict[int, int]:
    """Matching `[` -> `]` positions in one pass (a paragraph break clears open brackets)."""
    pairs: dict[int, int] = {}
    stack: list[int] = []
    n, i = len(t), 0
    while i < n:
        c = t[i]
        if c == "\\":
            i += 2
            continue
        if c == "[":
            stack.append(i)
        elif c == "]":
            if stack:
                pairs[stack.pop()] = i
        elif c == "\n" and (i in hard or (i + 1 < n and re.match(r"[ \t]*(?:\n|$)", t[i + 1:i + 100]))):
            stack.clear()
        i += 1
    return pairs


class ScanBudgetExceeded(Exception):
    """A file needs more inline-parse work than SCAN_BUDGET allows."""


def parse_inline_destination(t: str, p: int, budget: list[int] | None = None) -> tuple[str, int] | None:
    n, q = len(t), p + 1
    if budget is not None:
        budget[0] -= 1
        if budget[0] < 0:
            raise ScanBudgetExceeded()

    def skip_ws(pos: int) -> int:
        newlines = 0
        while pos < n and t[pos] in " \t\n":
            newlines += t[pos] == "\n"
            if newlines > 1:
                return -1
            pos += 1
        return pos

    q = skip_ws(q)
    if q < 0 or q >= n:
        return None
    if t[q] == "<":
        r = q + 1
        while r < n and t[r] not in ">\n" and r - q < MAX_PART:
            r += 2 if t[r] == "\\" else 1
        if r >= n or t[r] != ">":
            return None
        if budget is not None:
            budget[0] -= r - q
        dest, q = t[q + 1:r], r + 1
    else:
        depth, r = 0, q
        while r < n and r - q < MAX_PART:
            ch = t[r]
            if ch == "\\":
                r += 2
                continue
            if ch in " \t\n" or ord(ch) < 32:
                break
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    break
                depth -= 1
            r += 1
        if budget is not None:
            budget[0] -= r - q
            if budget[0] < 0:
                raise ScanBudgetExceeded()
        if depth != 0 or r - q >= MAX_PART:
            return None
        dest, q = t[q:r], r
    q = skip_ws(q)
    if q < 0 or q >= n:
        return None
    if t[q] in "\"'(":
        closer = ")" if t[q] == "(" else t[q]
        r = q + 1
        while r < n and t[r] != closer and r - q < MAX_PART:
            r += 2 if t[r] == "\\" else 1
        if budget is not None:
            budget[0] -= r - q
        if r >= n or t[r] != closer:
            return None
        q = skip_ws(r + 1)
        if q < 0 or q >= n:
            return None
    return (dest, q + 1) if t[q] == ")" else None


def extract_links(infos: list[LineInfo], stats: dict[str, int] | None = None) -> list[LinkItem]:
    """Link occurrences in the masked document (code and comments already blanked)."""
    lines = [i.masked for i in infos]
    defs: dict[str, tuple[str, int]] = {}
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        m = DEF_RE.match(line)
        if m and not m["label"].startswith("^") and DEF_REST_RE.fullmatch(m["rest"]):
            dest = m["dest"][1:-1] if m["dest"].startswith("<") else m["dest"]
            defs.setdefault(normalize_label(m["label"]), (dest, idx + 1))
            lines[idx] = ""
        elif idx + 1 < len(lines) and (m := DEF_LABEL_ONLY_RE.match(line)) and not m["label"].startswith("^"):
            m2 = re.match(r"^[ \t]*(<[^>\n]*>|\S+)(?P<rest>.*)$", lines[idx + 1])
            if m2 and DEF_REST_RE.fullmatch(m2["rest"]):
                dest = m2.group(1)[1:-1] if m2.group(1).startswith("<") else m2.group(1)
                defs.setdefault(normalize_label(m["label"]), (dest, idx + 1))
                lines[idx] = lines[idx + 1] = ""
                idx += 1
        idx += 1
    hard: set[int] = set()
    pos = 0
    for idx, line in enumerate(lines):
        if idx and infos[idx].starts_block:
            hard.add(pos - 1)
        pos += len(line) + 1
    text = mask_inline("\n".join(lines), hard, stats)
    budget = [SCAN_BUDGET]
    starts = [0]
    for m in re.finditer("\n", text):
        starts.append(m.end())

    def line_of(pos: int) -> int:
        return bisect.bisect_right(starts, pos)

    pairs = bracket_pairs(text, hard)
    used: set[str] = set()
    t = text
    items: list[LinkItem] = []
    skips: dict[int, int] = {}
    n, i = len(t), 0
    while i < n:
        if i in skips:
            i = skips[i]
            continue
        c = t[i]
        if c == "\\":
            i += 2
            continue
        if c == "<":
            m = AUTOLINK_RE.match(t, i) or EMAIL_AUTOLINK_RE.match(t, i)
            if m:
                value = m.group(1)
                items.append(LinkItem(line_of(i), "autolink", value if SCHEME_RE.match(value) else "mailto:" + value))
                i = m.end()
                continue
            m = HTML_LINK_RE.match(t, i)
            if m:
                items.append(LinkItem(line_of(i), "html", None, "html_link", "raw HTML link or image tag"))
                i = m.end()
                continue
            i += 1
            continue
        if c != "[":
            i += 1
            continue
        image = i > 0 and t[i - 1] == "!" and not (i > 1 and t[i - 2] == "\\")
        j = pairs.get(i)
        if j is None:
            i += 1
            continue
        inner = t[i + 1:j]
        if inner.startswith("^"):
            i = j + 1
            continue
        nxt = t[j + 1:j + 2]
        line = line_of(i)
        if nxt == "(":
            parsed = parse_inline_destination(t, j + 1, budget)
            if parsed:
                items.append(LinkItem(line, "image" if image else "inline", parsed[0]))
                skips[j + 1] = parsed[1]
            else:
                items.append(LinkItem(line, "inline", None, "unparseable", "inline link destination could not be parsed"))
        elif nxt == "[":
            k = pairs.get(j + 1)
            if k is not None:
                label = t[j + 2:k] if t[j + 2:k].strip() else inner
                skips[j + 1] = k + 1
                key = normalize_label(label)
                if key in defs:
                    used.add(key)
                    items.append(LinkItem(line, "reference_image" if image else "reference", defs[key][0]))
                else:
                    items.append(LinkItem(line, "reference", None, "undefined_reference", f"undefined reference label [{key}]"))
        elif normalize_label(inner) in defs:
            key = normalize_label(inner)
            used.add(key)
            items.append(LinkItem(line, "reference_image" if image else "reference", defs[key][0]))
        i += 1
    for key, (dest, line) in defs.items():
        if key not in used:
            items.append(LinkItem(line, "definition", dest))
    return items


# -------------------------------------------------------------------- link checking

def decode_destination(raw: str) -> tuple[str, str, str | None, bool]:
    """-> (path before percent-decoding, decoded path, decoded fragment or None, has fragment marker)."""
    dest = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", raw.strip())
    dest = html.unescape(dest)
    path, marker, frag = dest.partition("#")
    path = path.split("?", 1)[0]
    return path, unquote(path), (unquote(frag) if marker else None), bool(marker)


def resolve_repo_path(source_file: str, path: str) -> str | None:
    """Repository-relative path, or None when it escapes the repository root."""
    if path.startswith("/"):
        parts = path.split("/")
    else:
        parts = [*posixpath.dirname(source_file).split("/"), *path.split("/")] if "/" in source_file else path.split("/")
    stack: list[str] = []
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not stack:
                return None
            stack.pop()
        else:
            stack.append(part)
    return "/".join(stack)


@dataclass
class MarkdownDoc:
    scan: BlockScan | None
    reason: str  # "" when readable, else file_too_large | not_utf8


def parse_markdown(blob: bytes) -> MarkdownDoc:
    """Block-scan one Markdown blob. Oversized or non-UTF-8 files are unsupported."""
    if len(blob) > MAX_FILE_BYTES:
        return MarkdownDoc(None, "file_too_large")
    try:
        text = blob.decode("utf-8-sig")
    except UnicodeDecodeError:
        return MarkdownDoc(None, "not_utf8")
    return MarkdownDoc(scan_blocks(split_lines(text)), "")


class LinkChecker:
    def __init__(self, ctx: Context, tally: Tally):
        self.ctx, self.tally = ctx, tally
        self.tree = ctx.tree()
        self._docs: dict[str, tuple[list[str], bool]] = {}

    def doc_anchors(self, path: str) -> tuple[list[str], bool]:
        if path not in self._docs:
            sha = self.tree.entries[path].sha
            doc = parse_markdown(self.ctx.read_blobs([sha])[sha])
            if doc.scan is None:
                self._docs[path] = ([], True)
            else:
                infos = doc.scan.infos
                self._docs[path] = (heading_slugs(infos), has_unsupported_anchor_syntax(infos) or bool(doc.scan.notes))
        return self._docs[path]

    def check(self, file: str, item: LinkItem) -> None:
        t = self.tally
        if item.problem == "html_link":
            t.unsupported_item(file, item.line, "html_link", item.detail)
            return
        if item.problem == "unparseable":
            t.unsupported_item(file, item.line, "unparseable_link_destination", item.detail)
            return
        if item.problem == "undefined_reference":
            t.count(file, "undefined_reference")
            t.finding(file, item.line, "defect", "undefined_reference", "undefined_reference", item.detail)
            return
        assert item.dest is not None
        is_image = item.kind in ("image", "reference_image")
        raw_path, path, frag, has_frag = decode_destination(item.dest)
        if SCHEME_RE.match(raw_path) or raw_path.startswith("//"):
            t.count(file, "external_not_fetched")
            return
        if not path and not has_frag:
            t.count(file, "file_target")
            t.finding(file, item.line, "defect", "empty_destination", "file_target", "empty link destination")
            return
        category = "image" if is_image else ("anchor" if has_frag else "file_target")
        target = file if not path else resolve_repo_path(file, path)
        shown = item.dest.strip()[:200]
        if target is None:
            t.count(file, category)
            t.finding(file, item.line, "defect", "escapes_repository_root", category, shown)
            return
        status, resolved = self.lookup(target)
        if status == "unsupported":
            t.unsupported_item(file, item.line, "path_through_symlink_or_submodule", shown)
            return
        if status == "case_mismatch":
            t.count(file, "case_mismatch")
            t.finding(file, item.line, "warning", "case_mismatch", "case_mismatch", f"{shown} differs from {resolved} only by case")
            return
        if status == "ok" and path.endswith("/") and target in self.tree.entries and target not in self.tree.dirs:
            status = "missing"  # a trailing slash names a directory, not a file
        if status == "missing":
            t.count(file, category)
            rule = "image_target_missing" if is_image else "file_target_missing"
            t.finding(file, item.line, "defect", rule, category, shown)
            return
        if not has_frag or not frag or frag.casefold() == "top":
            t.count(file, category)  # `#top` is the HTML "scroll to top" fragment
            return
        self.check_fragment(file, item, category, resolved, frag, shown, is_image)

    def lookup(self, target: str) -> tuple[str, str]:
        tree = self.tree
        parts = target.split("/") if target else []
        for i in range(1, len(parts)):
            prefix = tree.entries.get("/".join(parts[:i]))
            if prefix and prefix.mode in (SYMLINK_MODE, SUBMODULE_MODE):
                return "unsupported", target
        if target == "" or target in tree.dirs or target in tree.entries:
            return "ok", target
        folded = tree.folded().get(target.casefold(), [])
        if folded:
            return "case_mismatch", sorted(folded)[0]
        return "missing", target

    def check_fragment(self, file: str, item: LinkItem, category: str, target: str, frag: str,
                       shown: str, is_image: bool) -> None:
        t, tree = self.tally, self.tree
        entry = tree.entries.get(target)
        reason = None
        if is_image:
            reason = "fragment_on_image"
        elif entry is None:
            reason = "fragment_on_directory"
        elif entry.mode in (SYMLINK_MODE, SUBMODULE_MODE):
            reason = "fragment_on_symlink_or_submodule"
        elif not target.lower().endswith(".md"):
            reason = "fragment_on_non_markdown_target"
        elif LINE_ANCHOR_RE.match(frag):
            reason = "line_anchor"
        if reason:
            t.unsupported_item(file, item.line, reason, shown)
            return
        slugs, unsupported_syntax = self.doc_anchors(target)
        if frag in slugs:
            t.count(file, category)
            return
        folded = [s for s in slugs if s.casefold() == frag.casefold()]
        if folded:
            t.count(file, "case_mismatch")
            t.finding(file, item.line, "warning", "case_mismatch", "case_mismatch", f"anchor #{frag} differs from #{folded[0]} only by case")
        elif unsupported_syntax:
            t.unsupported_item(file, item.line, "anchor_may_use_unsupported_syntax", shown)
        else:
            t.count(file, category)
            t.finding(file, item.line, "defect", "anchor_not_found", category, shown)


# --------------------------------------------------------------------- table parse

DELIM_CELL_RE = re.compile(r"^:?-+:?$")


def split_row(line: str) -> list[str]:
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


def ends_table(header: LineInfo, info: LineInfo) -> bool:
    line = info.masked
    return (not line.strip() or info.in_list != header.in_list or info.quote != header.quote
            or bool(HEADING_RE.match(line)) or bool(THEMATIC_RE.match(line)))


def scan_tables(file: str, infos: list[LineInfo], tally: Tally) -> None:
    n, i = len(infos), 0
    while i < n:
        info = infos[i]
        nxt = infos[i + 1] if i + 1 < n else None
        if nxt is None or not info.masked.strip() or not is_delimiter_row(nxt.masked) \
                or info.in_list != nxt.in_list or info.quote != nxt.quote:
            i += 1
            continue
        if info.quote:
            tally.unsupported_item(file, i + 1, "blockquote_table", "table inside a blockquote is not checked")
            i += 2
            continue
        if info.in_list:
            tally.unsupported_item(file, i + 1, "list_table", "table inside a list item is not checked")
            i += 2
            continue
        header_cells, delim_cells = split_row(info.masked), split_row(nxt.masked)
        if len(header_cells) != len(delim_cells):
            tally.count(file, "not_a_table")
            tally.finding(
                file, i + 1, "defect", "header_delimiter_mismatch", "not_a_table",
                f"header has {len(header_cells)} cells, delimiter row has {len(delim_cells)}: not a table in GFM",
            )
            i += 2
            continue
        tally.count(file, "table")
        j = i + 2
        while j < n and not ends_table(info, infos[j]):
            cells = split_row(infos[j].masked)
            if len(cells) != len(header_cells):
                tally.finding(
                    file, j + 1, "defect", "body_row_cell_mismatch", "table",
                    f"row has {len(cells)} cells, header has {len(header_cells)} (tolerated by GFM, flagged as a structure defect)",
                )
            j += 1
        i = j


def scan_html_tables(file: str, infos: list[LineInfo], tally: Tally) -> None:
    for idx, info in enumerate(infos):
        for _ in re.finditer(r"<table\b", info.masked, re.I):
            tally.unsupported_item(file, idx + 1, "html_table", "HTML table is not checked")


# ----------------------------------------------------------------------- runners

def markdown_files(ctx: Context, patterns: list[str] | None) -> tuple[list[str], list[str]]:
    """(files in scope, globs that matched no Markdown file at head)."""
    every = sorted(
        path for path, entry in ctx.tree().entries.items()
        if entry.kind == "blob" and entry.mode not in (SYMLINK_MODE, SUBMODULE_MODE) and path.lower().endswith(".md")
    )
    if not patterns:
        return every, []
    unmatched = [p for p in patterns if not any(fnmatch.fnmatchcase(f, p) for f in every)]
    return [f for f in every if any(fnmatch.fnmatchcase(f, p) for p in patterns)], unmatched


def scope_note(args: argparse.Namespace, unmatched: list[str], tally: Tally, record: dict[str, Any]) -> list[str]:
    parts = []
    if args.paths:
        parts.append("scope narrowed by --paths " + ", ".join(args.paths))
    else:
        parts.append("scope: all Markdown files at head")
    for glob in unmatched:
        tally.finding("", 0, "warning", "paths_glob_matched_nothing", "scope", glob)
        parts.append(f"glob matched nothing: {glob}")
    sub = record["changed_subset"]
    parts.append(f"changed subset: {sub['count']} validated in {len(sub['files'])} changed files, "
                 f"{sub['defect_count']} defects, {sub['unsupported_count']} unsupported")
    return parts


def finish_markdown(record: dict[str, Any], tally: Tally, unit: str, files: list[str],
                    args: argparse.Namespace, noun: str, unmatched: list[str]) -> dict[str, Any]:
    apply_tally(record, tally, unit, files)
    kind = "link_like" if noun == "links" else "table_like"
    masked = tally.masked[kind]
    record["check_config"]["masked_" + kind] = masked  # informational only
    notes = scope_note(args, unmatched, tally, record)
    if masked:
        notes.append(f"{masked} {'link-like items' if noun == 'links' else 'table delimiter rows'} sit in regions treated as code or comments (informational)")
    record["findings"] = tally.findings
    pop = record["population"]
    observed_counts = {**pop["by_category"], "total": pop["total_found"], "validated": pop["count"]}
    record["claimed_comparison"] = ce.compare_claims(args.claimed, observed_counts)
    defects = sum(1 for f in tally.findings if f["severity"] == "defect")
    warnings = sum(1 for f in tally.findings if f["severity"] == "warning")
    parts = [f"{pop['count']} {noun} validated in {len(files)} Markdown files at head",
             f"{defects} defects", f"{warnings} warnings", f"{len(tally.unsupported)} unsupported", *notes]
    mismatched = [c for c in record["claimed_comparison"] if not c["match"]]
    if mismatched:
        parts.append("claimed count differs for " + ", ".join(c["category"] for c in mismatched))
    if not files:
        status, reason = EXIT_EMPTY, "no Markdown files in scope"
    elif pop["count"] == 0:
        status, reason = EXIT_EMPTY, f"empty population: no {noun} were validated"
    else:
        status, reason = (EXIT_DEFECTS if defects else EXIT_OK), ""
    observed = (reason + "; " if reason else "") + ", ".join(parts)
    return ce.finalize(record, status, observed)


def scan_files(ctx: Context, files: list[str], tally: Tally, per_file: Callable[[str, BlockScan], None]) -> None:
    tree = ctx.tree()
    blobs = ctx.read_blobs([tree.entries[f].sha for f in files])
    for file in files:
        doc = parse_markdown(blobs[tree.entries[file].sha])
        if doc.scan is None:
            tally.unsupported_item(file, 0, doc.reason, "file was not scanned")
            continue
        for line, reason, detail in doc.scan.notes:
            tally.unsupported_item(file, line, reason, detail)
        tally.masked["link_like"] += doc.scan.masked_link_like
        tally.masked["table_like"] += doc.scan.masked_table_like
        try:
            per_file(file, doc.scan)
        except ScanBudgetExceeded:
            tally.unsupported_item(file, 0, "scan_budget_exceeded", "file needs more parsing work than the budget allows")


def run_md_links(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    record = ce.new_record("md-links", ctx)
    files, unmatched = markdown_files(ctx, args.paths)
    changed = set(ctx.changed_files()) & set(files)
    record["check_config"] = {"scope": "paths" if args.paths else "all_markdown_at_head", "paths": args.paths or [],
                              "unmatched_paths": unmatched}
    tally = Tally(LINK_CATEGORIES, LINK_VALIDATED, changed)
    checker = LinkChecker(ctx, tally)

    def per_file(file: str, scan: BlockScan) -> None:
        stats: dict[str, int] = {}
        items = extract_links(scan.infos, stats)
        tally.masked["link_like"] += stats.get("masked_link_like", 0)
        for item in items:
            checker.check(file, item)

    scan_files(ctx, files, tally, per_file)
    return finish_markdown(record, tally, "link", files, args, "links", unmatched)


def run_md_tables(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    record = ce.new_record("md-tables", ctx)
    files, unmatched = markdown_files(ctx, args.paths)
    changed = set(ctx.changed_files()) & set(files)
    record["check_config"] = {"scope": "paths" if args.paths else "all_markdown_at_head", "paths": args.paths or [],
                              "unmatched_paths": unmatched}
    tally = Tally(TABLE_CATEGORIES, TABLE_VALIDATED, changed)

    def per_file(file: str, scan: BlockScan) -> None:
        scan_tables(file, scan.infos, tally)
        scan_html_tables(file, scan.infos, tally)

    scan_files(ctx, files, tally, per_file)
    return finish_markdown(record, tally, "table", files, args, "tables", unmatched)


# ------------------------------------------------------------------------ diff-check

KNOWN_NONREGULAR = {"160000": "submodule_entry", "120000": "symlink_entry"}
ATTRS_OF_INTEREST = ("whitespace", "conflict-marker-size", "diff", "binary")


def parse_raw(raw: bytes) -> list[dict[str, str]]:
    """`git diff --raw -z` records: old/new mode, status and the (new) path."""
    toks = raw.split(b"\0")
    out: list[dict[str, str]] = []
    i = 0
    while i < len(toks):
        tok = toks[i]
        if not tok:
            i += 1
            continue
        fields = tok[1:].decode("ascii", "replace").split()
        if not tok.startswith(b":") or len(fields) < 5:
            raise Prerequisite("git_command_failed")
        npaths = 2 if fields[4][0] in "RC" else 1
        paths = [p.decode("utf-8", "replace") for p in toks[i + 1:i + 1 + npaths]]
        if len(paths) != npaths:
            raise Prerequisite("git_command_failed")
        out.append({"old_mode": fields[0], "new_mode": fields[1], "status": fields[4], "path": paths[-1]})
        i += 1 + npaths
    return out


def parse_numstat(raw: bytes) -> dict[str, int | None]:
    """`git diff --numstat -z` (rename form included): new path -> added lines, None for '-'."""
    toks = raw.split(b"\0")
    out: dict[str, int | None] = {}
    i = 0
    while i < len(toks):
        tok = toks[i]
        if not tok:
            i += 1
            continue
        parts = tok.decode("utf-8", "replace").split("\t", 2)
        if len(parts) != 3 or not (parts[0] == "-" or parts[0].isdigit()):
            raise Prerequisite("git_command_failed")
        if parts[2] == "":  # rename: old and new path follow as separate tokens
            if i + 2 >= len(toks):
                raise Prerequisite("git_command_failed")
            path, step = toks[i + 2].decode("utf-8", "replace"), 3
        else:
            path, step = parts[2], 1
        out[path] = None if parts[0] == "-" else int(parts[0])
        i += step
    return out


def parse_check_attr(raw: bytes) -> dict[str, dict[str, str]]:
    toks = raw.split(b"\0")
    out: dict[str, dict[str, str]] = {}
    for i in range(0, len(toks) - 2, 3):
        path, attr, value = (t.decode("utf-8", "replace") for t in toks[i:i + 3])
        out.setdefault(path, {})[attr] = value
    return out


def parse_check_output(raw: bytes, known: set[str], ignored: set[str] = frozenset()) -> tuple[list[tuple[str, int, str]], int, int]:
    """Whitespace findings from `git diff --check`. Splits on newline only (a content line may
    hold U+2028 or similar) and accepts a message line only for a path that is in the PR's
    population. Returns (findings, message-like lines that could not be attributed, hits on ignored paths)."""
    findings: list[tuple[str, int, str]] = []
    unparsed = ignored_hits = 0
    for line in raw.split(b"\n"):
        s = line.decode("utf-8", "replace").rstrip("\r")
        hit = None
        skip = False
        for m in re.finditer(r":(\d+): ", s):
            if s[:m.start()] in known:
                hit = (s[:m.start()], int(m.group(1)), s[m.end():].rstrip(".").strip())
                break
            if s[:m.start()] in ignored:
                skip = True
                break
        if skip:
            ignored_hits += 1
            continue
        if hit:
            findings.append(hit)
        elif not s.startswith("+") and re.match(r"^.+:\d+: ", s):
            unparsed += 1
    return findings, unparsed, ignored_hits


def run_diff_check(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    assert ctx.git is not None
    record = ce.new_record("diff-check", ctx)
    if ce.has_local_attributes(ctx):
        raise Prerequisite("local_attributes_present")
    rng = f"{ctx.base}...{ctx.head}"
    common = ["--no-color", "--no-ext-diff", "--no-textconv", "-M", "--no-relative"]
    # every call below uses the same pinned git: attributes from the head tree, pinned whitespace rules
    pinned = ce.Git(ctx.repo_dir, extra_global=(f"--attr-source={ctx.head}", "-c", f"core.whitespace={ce.PINNED_WHITESPACE}"))
    raw_entries = parse_raw(pinned.run(["diff", "--raw", "-z", *common, rng]).stdout)
    numstat = parse_numstat(pinned.run(["diff", "--numstat", "-z", *common, rng]).stdout)
    tally = Tally(DIFF_CATEGORIES, ("added_line",), set(), non_additive=("file",))
    tree = ctx.tree()
    special = {e["path"]: KNOWN_NONREGULAR[e["new_mode"]] for e in raw_entries if e["new_mode"] in KNOWN_NONREGULAR}
    for path, reason in sorted(special.items()):
        tally.unsupported_item(path, 0, reason, "submodule or symlink entry has no text lines to check")
    added: dict[str, int] = {}
    unchecked_text: list[str] = []
    for path, adds in numstat.items():
        if path in special:
            continue
        if adds is None:
            entry = tree.entries.get(path)
            blob = ctx.read_blobs([entry.sha])[entry.sha] if entry else b"\0"
            if b"\0" in blob[:8000]:
                tally.unsupported_item(path, 0, "binary_file", "binary file cannot be whitespace-checked")
            else:
                unchecked_text.append(path)
                tally.unsupported_item(path, 0, "diff_attribute_disables_check", "text file excluded from the check by its diff attribute")
        elif adds > 0:
            added[path] = adds
            tally.count(path, "added_line", adds)
            tally.count(path, "file")
    # attribute effects on the checked files (macros are expanded by `check-attr -a`)
    names = sorted([*added, *unchecked_text])
    overrides: list[dict[str, str]] = []
    if names:
        attrs = parse_check_attr(pinned.run(["check-attr", "-a", "-z", "--stdin"],
                                            input=b"\0".join(n.encode("utf-8") for n in names) + b"\0").stdout)
        for path in names:
            for attr in ATTRS_OF_INTEREST:
                value = attrs.get(path, {}).get(attr)
                if value is None or (attr == "diff" and path in added and value != "unset"):
                    continue  # a diff driver name only selects a driver; it does not stop the check
                overrides.append({"file": path, "attribute": attr, "value": value})
    attrs_changed = any(e["path"].rsplit("/", 1)[-1] == ".gitattributes" for e in raw_entries)
    gitattributes = [p for p in tree.entries if p == ".gitattributes" or p.endswith("/.gitattributes")]
    blobs = ctx.read_blobs([tree.entries[p].sha for p in gitattributes])
    attr_files = sorted(p for p in gitattributes if b"whitespace" in blobs[tree.entries[p].sha])
    record["check_config"] = {
        "core_whitespace": ce.PINNED_WHITESPACE,
        "attributes_source": "head_tree",
        "head_gitattributes_with_whitespace": attr_files,
        "attribute_overrides": overrides,
        "attributes_changed_by_pr": attrs_changed,
    }
    for o in overrides:
        tally.finding(o["file"], 0, "warning", "attribute_overrides_check", "attribute_override",
                      f"{o['attribute']}={o['value']} changes how this file is checked")
    # the check itself, parsed positionally against the PR's known paths; fail closed
    proc = pinned.run(["diff", "--check", *common, rng], ok=(0, 2))
    known = set(numstat) - set(special)  # a file with no added lines can still gain "new blank line at EOF"
    parsed, unparsed, ignored_hits = parse_check_output(proc.stdout, known, set(special))
    if unparsed or (proc.returncode == 2 and not parsed and not ignored_hits) or (proc.returncode == 0 and (parsed or ignored_hits)):
        raise Prerequisite("check_output_unparsed")
    for path, line, message in parsed:
        tally.finding(path, line, "defect", "whitespace_error", "added_line", message)
    apply_tally(record, tally, "added_line", sorted(added))
    record["changed_subset"] = None  # every file in this population is a changed file
    record["population"]["changed_files"] = sorted(added)
    pop = record["population"]
    observed_counts = {**pop["by_category"], "total": pop["total_found"], "validated": pop["count"]}
    record["claimed_comparison"] = ce.compare_claims(args.claimed, observed_counts)
    defects = len(parsed)
    detail = (f"{pop['by_category']['added_line']} added lines in {len(added)} text files, {defects} whitespace errors, "
              f"{len(tally.unsupported)} entries not checked (binary, submodule, symlink or diff attribute)")
    if overrides:
        detail += "; attributes change the rules for " + ", ".join(sorted({o["file"] for o in overrides}))
    detail += "; attributes file changed by this PR: " + ("yes" if attrs_changed else "no")
    if defects:
        return ce.finalize(record, EXIT_DEFECTS, detail)
    if pop["count"] == 0:
        return ce.finalize(record, EXIT_EMPTY, "empty population: no added text lines checked in the PR range; " + detail)
    return ce.finalize(record, EXIT_DEFECTS if defects else EXIT_OK, detail)


# ---------------------------------------------------------------------------- CLI

def parse_claimed(value: str) -> tuple[str, int]:
    cat, sep, num = value.partition("=")
    if not sep or not cat or not num.isdigit():
        raise argparse.ArgumentTypeError("expected CATEGORY=N with N a non-negative integer")
    return cat, int(num)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="reproduce_claims.py", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("md-links", "check Markdown links, images and ATX heading anchors"),
        ("md-tables", "check GFM table structure"),
        ("diff-check", "run git diff --check over base...head from git objects"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--repository", required=True, help="label such as owner/name; never a local path")
        p.add_argument("--base", required=True, help="base revision")
        p.add_argument("--head", required=True, help="head revision")
        p.add_argument("--repo", default=".", help="git repository directory (default: current)")
        p.add_argument("--claimed", action="append", default=[], type=parse_claimed, metavar="CATEGORY=N",
                       help="author-claimed count to compare (category, total or validated)")
        p.add_argument("--json", action="store_true", help="print the evidence record as JSON")
        if name != "diff-check":
            p.add_argument("--paths", nargs="+", metavar="GLOB", help="restrict to these paths (fnmatch)")
    return parser


RUNNERS: dict[str, Callable[[Context, argparse.Namespace], dict[str, Any]]] = {
    "md-links": run_md_links,
    "md-tables": run_md_tables,
    "diff-check": run_diff_check,
}


def format_text(record: dict[str, Any]) -> str:
    lines = [f"{record['check']}: exit {record['exit_status']}: {record['observed_result']}"]
    if record["missing_prerequisite"]:
        lines.append(f"missing prerequisite: {record['missing_prerequisite']}")
    for f in record["findings"]:
        lines.append(f"  {f['severity']} {f['rule']} {f['file']}:{f['line']} {f['detail']}")
    for u in record["unsupported"]:
        lines.append(f"  unsupported {u['reason']} {u['file']}:{u['line']}")
    for c in record["claimed_comparison"]:
        lines.append(f"  claimed {c['category']}={c['claimed']} observed={c['observed']} match={c['match']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not ce.valid_repository_label(args.repository):
        parser.error("--repository must be a label such as owner/name, not a path")
    ctx = Context(repo_dir=args.repo, repository=args.repository, base_arg=args.base, head_arg=args.head)
    try:
        ce.open_context(ctx, need_attr_source=args.command == "diff-check")
        record = RUNNERS[args.command](ctx, args)
    except Prerequisite as exc:
        record = ce.prerequisite_record(args.command, ctx, exc.code)
    except Exception:  # noqa: BLE001 - never leak tracebacks or paths into evidence
        record = ce.prerequisite_record(args.command, ctx, "internal_error")
    print(json.dumps(record, indent=2, ensure_ascii=False) if args.json else format_text(record))
    return int(record["exit_status"])


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
