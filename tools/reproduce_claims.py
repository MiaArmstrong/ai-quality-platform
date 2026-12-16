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

Safety: Python standard library plus the git binary, fixed argv lists, no shell,
no writes, no network. Content is read from git objects at --head; the working
tree is never read. --repository is a required label (for example owner/name)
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
  record.defect_count     -> evidence.defect_count
  record.unsupported_count-> evidence.unsupported_count
  record.record_sha256    -> evidence.record_sha256
  the full record JSON    -> the artifact that evidence.record_ref points to
  record.claimed_comparison -> compared with the ledger claim's claimed_population

Scope and limits (documented, not hidden):
- md-links and md-tables examine ALL Markdown files (*.md) at --head (or those
  matching --paths, fnmatch semantics); the PR's changed files are reported as a
  separate subset in `changed_subset`.
- External URLs (any scheme, including mailto) are counted but never fetched, so
  they are not part of the validated population.
- Unsupported syntax is reported in `unsupported`, never counted as validated.
- Anchors are checked against ATX headings (GitHub slug rule). Setext headings and
  raw HTML anchors are unsupported: an anchor that is not found in a file that uses
  them is reported as unsupported, not as a defect.
- A link that differs from a tree path only by letter case is a `case_mismatch`
  warning (it fails on case-sensitive file systems) and is not a defect.
- diff-check reads attributes from --head (`git --attr-source`), pins
  core.whitespace, and ignores local and global git configuration. Git still reads
  `.git/info/attributes` and gives it precedence; a non-empty file makes the run
  exit 2 (`local_attributes_present`) rather than silently hide whitespace errors.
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

    def __init__(self, categories: tuple[str, ...], validated: tuple[str, ...], changed: set[str]):
        self.categories, self.validated, self.changed = categories, validated, changed
        self.all: Counter[str] = Counter()
        self.sub: Counter[str] = Counter()
        self.findings: list[dict[str, Any]] = []
        self.unsupported: list[dict[str, Any]] = []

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
        return sum(counter.get(c, 0) for c in self.categories)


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

FENCE_RE = re.compile(r"^[ \t]*(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
QUOTE_RE = re.compile(r"^ {0,3}>")
QUOTE_STRIP_RE = re.compile(r"^(?: {0,3}>[ \t]?)+")
LIST_RE = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])(?:[ \t]|$)")
HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*))?$")
THEMATIC_RE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
SETEXT_RE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
HTML_ANCHOR_RE = re.compile(r"<[a-zA-Z][^>]*\b(?:id|name)\s*=", re.I | re.S)


@dataclass
class LineInfo:
    masked: str  # code blocks and HTML comments replaced by spaces, same length
    in_list: bool
    quote: bool
    indent: int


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


def strip_comments(line: str, in_comment: bool) -> tuple[str, bool]:
    out, i = [], 0
    while i < len(line):
        if in_comment:
            j = line.find("-->", i)
            if j == -1:
                out.append(" " * (len(line) - i))
                i = len(line)
            else:
                out.append(" " * (j + 3 - i))
                i, in_comment = j + 3, False
        else:
            j = line.find("<!--", i)
            if j == -1:
                out.append(line[i:])
                break
            out.append(line[i:j])
            k = line.find("-->", j + 4)
            if k == -1:
                out.append(" " * (len(line) - j))
                i, in_comment = len(line), True
            else:
                out.append(" " * (k + 3 - j))
                i = k + 3
    return "".join(out), in_comment


def block_mask(lines: list[str]) -> list[LineInfo]:
    """Blank fenced code, indented code and HTML comments (length preserved)."""
    infos: list[LineInfo] = []
    fence: tuple[str, int] | None = None
    in_comment = in_list = in_indented = False
    prev_blank = True
    for raw in lines:
        indent = leading_width(raw)
        quote = bool(QUOTE_RE.match(raw))
        unquoted = QUOTE_STRIP_RE.sub("", raw) if quote else raw
        if fence:
            m = FENCE_RE.match(unquoted)
            if m and m["fence"][0] == fence[0] and len(m["fence"]) >= fence[1] and not m["info"].strip():
                fence, prev_blank = None, True
            infos.append(LineInfo(" " * len(raw), in_list, quote, indent))
            continue
        blank = not raw.strip()
        if not in_comment:
            if not blank and not in_list and indent >= 4 and (prev_blank or in_indented):
                in_indented, prev_blank = True, False
                infos.append(LineInfo(" " * len(raw), in_list, quote, indent))
                continue
            m = FENCE_RE.match(unquoted)
            if m and not (m["fence"][0] == "`" and "`" in m["info"]):
                fence, in_indented, prev_blank = (m["fence"][0], len(m["fence"])), False, True
                infos.append(LineInfo(" " * len(raw), in_list, quote, indent))
                continue
        masked, in_comment = strip_comments(raw, in_comment)
        masked_blank = not masked.strip()
        if not masked_blank:
            if LIST_RE.match(raw):
                in_list = True
            elif indent < 2:
                in_list = False
        if not masked_blank:
            in_indented = False
        infos.append(LineInfo(masked, in_list, quote, indent))
        prev_blank = masked_blank
    return infos


def mask_code_spans(text: str) -> str:
    """Blank inline code spans (a span never crosses a blank line)."""
    out = list(text)
    n, i = len(text), 0
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c != "`":
            i += 1
            continue
        j = i
        while j < n and text[j] == "`":
            j += 1
        run, k, end = j - i, j, None
        while k < n:
            if text[k] == "`":
                m = k
                while m < n and text[m] == "`":
                    m += 1
                if m - k == run:
                    end = m
                    break
                k = m
            elif text[k] == "\n" and re.match(r"[ \t]*(?:\n|$)", text[k + 1:k + 200]):
                break
            else:
                k += 1
        if end is None:
            i = j
            continue
        for p in range(i, end):
            if out[p] != "\n":
                out[p] = " "
        i = end
    return "".join(out)


# ------------------------------------------------------------------------ headings

def render_heading_text(text: str) -> str:
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\[[^\]]*\]", r"\1", text)
    text = re.sub(r"</?[A-Za-z][^>]*>", "", text)
    text = text.replace("`", "")
    text = re.sub(r"(\*\*|\*|~~)", "", text)
    text = re.sub(r"(?<![\w])_+([^_]+?)_+(?![\w])", r"\1", text)
    text = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", text)
    return html.unescape(text).strip()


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
        if not m or info.quote:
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
                and not LIST_RE.match(prev) and not QUOTE_RE.match(prev) and "|" not in prev:
            return True
        prev = line
    return bool(HTML_ANCHOR_RE.search("\n".join(i.masked for i in infos)))


# ----------------------------------------------------------------------- link parse

DEF_RE = re.compile(
    r"^ {0,3}\[(?P<label>(?:[^\]\\\[]|\\.)+)\]:[ \t]*(?P<dest><[^>\n]*>|\S+)"
    r"(?P<rest>(?:[ \t]+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?)[ \t]*$"
)
SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]+:")
AUTOLINK_RE = re.compile(r"<([A-Za-z][A-Za-z0-9+.\-]{1,31}:[^\s<>]*)>")
EMAIL_AUTOLINK_RE = re.compile(r"<([A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+)>")
HTML_LINK_RE = re.compile(r"<(?:a|img)\s[^>]*\b(?:href|src)\s*=", re.I | re.S)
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


def find_closing_bracket(t: str, i: int) -> int | None:
    depth, n, j = 0, len(t), i
    while j < n:
        c = t[j]
        if c == "\\":
            j += 2
            continue
        if c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                return j
        elif c == "\n" and re.match(r"[ \t]*(?:\n|$)", t[j + 1:j + 200]):
            return None
        j += 1
    return None


def parse_inline_destination(t: str, p: int) -> tuple[str, int] | None:
    n, q = len(t), p + 1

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
        while r < n and t[r] not in ">\n":
            r += 2 if t[r] == "\\" else 1
        if r >= n or t[r] != ">":
            return None
        dest, q = t[q + 1:r], r + 1
    else:
        depth, r = 0, q
        while r < n:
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
        if depth != 0:
            return None
        dest, q = t[q:r], r
    q = skip_ws(q)
    if q < 0 or q >= n:
        return None
    if t[q] in "\"'(":
        closer = ")" if t[q] == "(" else t[q]
        r = q + 1
        while r < n and t[r] != closer:
            r += 2 if t[r] == "\\" else 1
        if r >= n:
            return None
        q = skip_ws(r + 1)
        if q < 0 or q >= n:
            return None
    return (dest, q + 1) if t[q] == ")" else None


def extract_links(infos: list[LineInfo]) -> list[LinkItem]:
    """Link occurrences in the masked document (code and comments already blanked)."""
    text = mask_code_spans("\n".join(i.masked for i in infos))
    starts = [0]
    for m in re.finditer("\n", text):
        starts.append(m.end())

    def line_of(pos: int) -> int:
        return bisect.bisect_right(starts, pos)

    # reference definitions (blanked afterwards so they are not parsed as shortcut links)
    defs: dict[str, tuple[str, int]] = {}
    lines = text.split("\n")
    for idx, line in enumerate(lines):
        m = DEF_RE.match(line)
        if m and not m["label"].startswith("^"):
            dest = m["dest"][1:-1] if m["dest"].startswith("<") else m["dest"]
            defs.setdefault(normalize_label(m["label"]), (dest, idx + 1))
            lines[idx] = " " * len(line)
    used: set[str] = set()
    t = "\n".join(lines)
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
        j = find_closing_bracket(t, i)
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
            parsed = parse_inline_destination(t, j + 1)
            if parsed:
                items.append(LinkItem(line, "image" if image else "inline", parsed[0]))
                skips[j + 1] = parsed[1]
            else:
                items.append(LinkItem(line, "inline", None, "unparseable", "inline link destination could not be parsed"))
        elif nxt == "[":
            k = find_closing_bracket(t, j + 1)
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

def decode_destination(raw: str) -> tuple[str, str | None, bool]:
    """-> (path, fragment or None, has_fragment_marker)."""
    dest = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", raw.strip())
    dest = html.unescape(dest)
    path, marker, frag = dest.partition("#")
    path = path.split("?", 1)[0]
    return unquote(path), (unquote(frag) if marker else None), bool(marker)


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


class LinkChecker:
    def __init__(self, ctx: Context, tally: Tally):
        self.ctx, self.tally = ctx, tally
        self.tree = ctx.tree()
        self._docs: dict[str, tuple[list[str], bool]] = {}

    def doc_anchors(self, path: str) -> tuple[list[str], bool]:
        if path not in self._docs:
            blob = self.ctx.read_blobs([self.tree.entries[path].sha])[self.tree.entries[path].sha]
            infos = block_mask(split_lines(blob.decode("utf-8", "replace")))
            self._docs[path] = (heading_slugs(infos), has_unsupported_anchor_syntax(infos))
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
        path, frag, has_frag = decode_destination(item.dest)
        if SCHEME_RE.match(path) or path.startswith("//"):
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
        if status == "missing":
            t.count(file, category)
            rule = "image_target_missing" if is_image else "file_target_missing"
            t.finding(file, item.line, "defect", rule, category, shown)
            return
        if not has_frag or not frag:
            t.count(file, category)
            return
        self.check_fragment(file, item, category, resolved, frag, shown, is_image)

    def lookup(self, target: str) -> tuple[str, str]:
        tree = self.tree
        if target == "" or target in tree.dirs or target in tree.entries:
            parts = target.split("/") if target else []
            for i in range(1, len(parts)):
                prefix = tree.entries.get("/".join(parts[:i]))
                if prefix and prefix.mode in (SYMLINK_MODE, SUBMODULE_MODE):
                    return "unsupported", target
            entry = tree.entries.get(target)
            if entry and entry.mode in (SYMLINK_MODE, SUBMODULE_MODE):
                return "special", target
            return "ok", target
        parts = target.split("/")
        for i in range(1, len(parts)):
            prefix = tree.entries.get("/".join(parts[:i]))
            if prefix and prefix.mode in (SYMLINK_MODE, SUBMODULE_MODE):
                return "unsupported", target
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


def ends_table(info: LineInfo) -> bool:
    line = info.masked
    return (not line.strip() or bool(HEADING_RE.match(line)) or bool(QUOTE_RE.match(line))
            or bool(LIST_RE.match(line)) or bool(THEMATIC_RE.match(line)))


def scan_tables(file: str, infos: list[LineInfo], tally: Tally) -> None:
    n, i = len(infos), 0
    while i < n:
        info = infos[i]
        nxt = infos[i + 1] if i + 1 < n else None
        if nxt is None or not info.masked.strip():
            i += 1
            continue
        header_line = QUOTE_STRIP_RE.sub("", info.masked) if info.quote else info.masked
        delim_line = QUOTE_STRIP_RE.sub("", nxt.masked) if nxt.quote else nxt.masked
        if not is_delimiter_row(delim_line):
            i += 1
            continue
        if info.quote or nxt.quote:
            tally.unsupported_item(file, i + 1, "blockquote_table", "table inside a blockquote is not checked")
            i += 2
            continue
        if info.in_list and info.indent >= 2:
            tally.unsupported_item(file, i + 1, "list_table", "table inside a list item is not checked")
            i += 2
            continue
        header_cells, delim_cells = split_row(header_line), split_row(delim_line)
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
        while j < n and not ends_table(infos[j]):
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

def markdown_files(ctx: Context, patterns: list[str] | None) -> list[str]:
    files = []
    for path, entry in ctx.tree().entries.items():
        if entry.kind != "blob" or entry.mode in (SYMLINK_MODE, SUBMODULE_MODE):
            continue
        if not path.lower().endswith(".md"):
            continue
        if patterns and not any(fnmatch.fnmatchcase(path, p) for p in patterns):
            continue
        files.append(path)
    return sorted(files)


def finish_markdown(record: dict[str, Any], tally: Tally, unit: str, files: list[str],
                    args: argparse.Namespace, label: str, noun: str) -> dict[str, Any]:
    apply_tally(record, tally, unit, files)
    pop = record["population"]
    observed_counts = {**pop["by_category"], "total": pop["total_found"], "validated": pop["count"]}
    record["claimed_comparison"] = ce.compare_claims(args.claimed, observed_counts)
    defects = sum(1 for f in tally.findings if f["severity"] == "defect")
    warnings = sum(1 for f in tally.findings if f["severity"] == "warning")
    parts = [f"{pop['count']} {noun} validated in {len(files)} Markdown files at head",
             f"{defects} defects", f"{warnings} warnings", f"{len(tally.unsupported)} unsupported"]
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


def run_md_links(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    record = ce.new_record("md-links", ctx)
    files = markdown_files(ctx, args.paths)
    changed = set(ctx.changed_files()) & set(files)
    record["check_config"] = {"scope": "paths" if args.paths else "all_markdown_at_head", "paths": args.paths or []}
    tally = Tally(LINK_CATEGORIES, LINK_VALIDATED, changed)
    tree = ctx.tree()
    blobs = ctx.read_blobs([tree.entries[f].sha for f in files])
    checker = LinkChecker(ctx, tally)
    for file in files:
        infos = block_mask(split_lines(blobs[tree.entries[file].sha].decode("utf-8", "replace")))
        for item in extract_links(infos):
            checker.check(file, item)
    return finish_markdown(record, tally, "link", files, args, "links", "links")


def run_md_tables(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    record = ce.new_record("md-tables", ctx)
    files = markdown_files(ctx, args.paths)
    changed = set(ctx.changed_files()) & set(files)
    record["check_config"] = {"scope": "paths" if args.paths else "all_markdown_at_head", "paths": args.paths or []}
    tally = Tally(TABLE_CATEGORIES, TABLE_VALIDATED, changed)
    tree = ctx.tree()
    blobs = ctx.read_blobs([tree.entries[f].sha for f in files])
    for file in files:
        infos = block_mask(split_lines(blobs[tree.entries[file].sha].decode("utf-8", "replace")))
        scan_tables(file, infos, tally)
        scan_html_tables(file, infos, tally)
    return finish_markdown(record, tally, "table", files, args, "tables", "tables")


WS_LINE_RE = re.compile(r"^(?P<path>.+):(?P<line>\d+): (?P<msg>.+?)\.?$")


def run_diff_check(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    assert ctx.git is not None
    record = ce.new_record("diff-check", ctx)
    if ce.has_local_attributes(ctx):
        raise Prerequisite("local_attributes_present")
    rng = f"{ctx.base}...{ctx.head}"
    common = ["--no-color", "--no-ext-diff", "--no-textconv", "--no-renames"]
    # population: added text lines per file, from git objects
    numstat = ctx.git.run(["diff", "--numstat", "-z", *common, rng]).stdout
    added: dict[str, int] = {}
    tally = Tally(DIFF_CATEGORIES, ("added_line",), set())
    for raw in numstat.split(b"\0"):
        if not raw:
            continue
        adds, _, rest = raw.decode("utf-8", "replace").partition("\t")
        _dels, _, path = rest.partition("\t")
        if adds == "-":
            tally.unsupported_item(path, 0, "binary_file", "binary file cannot be whitespace-checked")
        elif int(adds) > 0:
            added[path] = int(adds)
            tally.count(path, "added_line", int(adds))
            tally.count(path, "file")
    attr_files = []
    tree = ctx.tree()
    gitattributes = [p for p in tree.entries if p == ".gitattributes" or p.endswith("/.gitattributes")]
    blobs = ctx.read_blobs([tree.entries[p].sha for p in gitattributes])
    for p in sorted(gitattributes):
        if b"whitespace" in blobs[tree.entries[p].sha]:
            attr_files.append(p)
    record["check_config"] = {
        "core_whitespace": ce.PINNED_WHITESPACE,
        "attributes_source": "head_tree",
        "head_gitattributes_with_whitespace": attr_files,
    }
    ws_git = ce.Git(ctx.repo_dir, extra_global=(f"--attr-source={ctx.head}", "-c", f"core.whitespace={ce.PINNED_WHITESPACE}"))
    proc = ws_git.run(["diff", "--check", *common, rng], ok=(0, 2))
    for line in proc.stdout.decode("utf-8", "replace").splitlines():
        m = WS_LINE_RE.match(line)
        if m and not line.startswith("+") and not line.startswith(" "):
            tally.finding(m["path"], int(m["line"]), "defect", "whitespace_error", "added_line", m["msg"])
    apply_tally(record, tally, "added_line", sorted(added))
    record["changed_subset"] = None  # every file in this population is a changed file
    record["population"]["changed_files"] = sorted(added)
    pop = record["population"]
    observed_counts = {**pop["by_category"], "total": pop["total_found"], "validated": pop["count"]}
    record["claimed_comparison"] = ce.compare_claims(args.claimed, observed_counts)
    defects = len(tally.findings)
    detail = f"{pop['by_category']['added_line']} added lines in {len(added)} text files, {defects} whitespace errors, {len(tally.unsupported)} binary files not checked"
    if pop["count"] == 0:
        return ce.finalize(record, EXIT_EMPTY, "empty population: no added text lines in the PR range; " + detail)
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
