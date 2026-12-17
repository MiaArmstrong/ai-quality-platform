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

Safety: diff-check uses the Python standard library plus the git binary. md-links and
md-tables also need markdown-it-py (requirements-dev.txt); without it they exit 2 with
`missing_prerequisite` = markdown_parser_missing. The tool never puts the checked
repository on the import path and reads it only through git objects, but Python itself can:
the parser (and `tools`) would be imported from the repository with PYTHONPATH=. or an empty
PYTHONPATH element, or with `python -m tools.reproduce_claims` run from inside the checkout
(the working directory is then on sys.path). Run it as `python -I tools/reproduce_claims.py`
from a trusted copy of the tool, with --repo pointing at the repository under check. Fixed
argv lists, no shell. A whole run has no time budget: each file is bounded (200,000 bytes),
but many large hostile files can add up to minutes. The tool itself writes nothing and opens no network connection; git is resolved to
an absolute path outside the repository, replacement objects, lazy fetching and every
network protocol are disabled, and partial clones are refused. Content is read from git
objects at --head; the tool does not read the working tree. --repository is a required
label (for example owner/name) and is never derived from the local path. Records contain
no raw git stderr, no tracebacks and no local paths.

Exit codes: 0 clean and the population is non-empty; 1 defects found;
2 prerequisite or usage problem (stable code in `missing_prerequisite`);
3 empty or vacuous population (nothing was actually checked).

What a record is: an evidence record (`claim-check-evidence/v1`, schema
.agents/schemas/claim-check-evidence.v1.schema.json) is evidence of a run only if
this tool really ran. The tool cannot prove that, and the record's
`record_sha256` is a digest of its own canonical JSON, not a signature. A clean
record means the checked population had no defects; it does not mean the PR is
correct.

Mapping from this record to the stage-ledger `evidence` object (frozen in PR 1 and
implemented by the optional `validation_claims` section of
.agents/schemas/qa-team-report-ledger.v1.schema.json; the report checker
tools/check_qa_team_report.py applies the claim-* rules to it):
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
                             the PR changed the attributes file)
  record.defect_count     -> evidence.defect_count
  record.unsupported_count-> evidence.unsupported_count
  record.record_sha256    -> evidence.record_sha256
  the full record JSON    -> the artifact that evidence.record_ref points to
  record.claimed_comparison -> compared with the ledger claim's claimed_population
  Added by the executor (not in the record): evidence.source = independent_run,
  evidence.execution_kind, evidence.executed_by_agent_id (the execute stage's agent),
  evidence.record_ref (the artifact that holds the full record).
  Copy each value as printed: at exit 2 population is null and the ran_in revisions may be
  null; at exit 3 the population has count 0. Valid by_category names: md-links file_target,
  anchor, image, case_mismatch, undefined_reference, external_not_fetched, unsupported;
  md-tables table, not_a_table, unsupported; diff-check added_line, file, unsupported. A
  claimed count may also name total_found or validated.

Scope and limits (documented, not hidden):
- md-links and md-tables examine ALL Markdown files (*.md) at --head (or those
  matching --paths, fnmatch semantics; a glob that matches nothing is reported); the
  PR's changed files are reported as a separate subset in `changed_subset`.
- External URLs (any scheme, including mailto) are counted but never fetched, so
  they are not part of the validated population. Bare URLs in text (no link syntax)
  are not counted at all.
- What md-links recognises (it does not check "all links"): inline links, images,
  reference links and definitions, autolinks and, from raw HTML, `<a href>` and
  `<img src>` whose value is an external URL (counted, never fetched; attribute values
  may contain ">" and closed comments are removed first, also at the start of an HTML
  block). Markdown is parsed with markdown-it-py
  (CommonMark plus GFM tables); code spans, code blocks and HTML comments are never
  links. A reference link with no definition (`[x][ref]`, `[x][]`) is a defect even
  though the parser renders it as text; for that reason prose such as `a[0][1]` is also
  reported. Reference definitions count once where they are used (or once where they are
  defined when no link uses them). Footnotes are not CommonMark: a line starting with
  `[^` is read as ordinary text, so links inside a footnote definition are checked, and
  `[^n]` references are never undefined references. Brackets inside the first label are
  allowed one level deep (`[[1]][ref]`).
- What md-tables recognises: GFM tables as the parser finds them, including tables in
  lists and blockquotes. Cells are recounted from the source line (an unescaped pipe
  always splits a cell, also inside a code span, as on GitHub) because the parser drops
  cells beyond the header width. A header/delimiter pair with different cell counts is
  reported as "not a table in GFM", also when the parser alone would accept it. Three
  shapes that render as plain text are reported as unsupported: a delimiter row inside an
  HTML block (`table_in_html_block`), a delimiter row that starts a paragraph
  (`orphan_delimiter_row`, for example after a blank line under the header), and a line
  made only of pipes, dashes, colons and spaces that is not a valid delimiter row
  (`malformed_delimiter_row`). Other table-like prose is not detected.
- Unsupported syntax is reported in `unsupported`, never counted as validated: raw HTML
  links or images with a non-external value, `<table>` HTML, Markdown link syntax inside
  an HTML block (it is not rendered as a link), an inline link the parser rejected (for
  example a space in the destination), a reference whose label contains markup or that
  the parser did not resolve although it is defined, a line that looks like a reference
  definition but is still text, fragments on non-Markdown/symlink/submodule targets,
  code fences, HTML comments and `<pre>`/`<script>`/`<style>`/`<textarea>` blocks that are
  never closed, nesting beyond the parser's
  limit, files over 200,000 bytes (the parser's cost grows with file size) and files
  that are not UTF-8. A footnote's indented continuation paragraph is parsed as
  indented code, so its links are not checked: a file with footnotes and an indented
  block that holds `[` or `|` reports `footnote_continuation_not_scanned` (once per file,
  by both md-links and md-tables).
- Listings are capped at 200 items per file and kind. A cap shortens the listing only:
  `defect_count` stays exact (one `findings_truncated` warning summarises the rest), the
  exit status is unchanged, and unsupported items beyond the cap are summarised by one
  `unparsed_link_items_truncated` or `notes_truncated` item.
- NOT detected: link syntax the parser handles differently from GitHub (the tool
  follows markdown-it-py, CommonMark 0.31 plus GFM tables), bare URLs and GFM
  autolink literals, and anything in a link-like construct that renders as text on
  purpose. Line numbers are the block's start line plus the line breaks inside the
  paragraph: exact in ordinary text, at worst the block's first line.
- Anchors are checked against headings (ATX and setext; GitHub slug rule; headings in
  lists and quotes count; images and raw HTML in a heading add no text, so
  `# ![Logo](l.png) Project` is `#-project`). A file with raw HTML headings or `id=`/`name=` anchors (`data-id=` is not one) makes a missing
  anchor unsupported instead of a defect, as does a file with unsupported constructs
  above. `#top` is accepted.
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
import contextlib
import fnmatch
import json
import posixpath
import re
import sys
from collections import Counter
from collections.abc import Iterator
from typing import Any, Callable
from urllib.parse import unquote

if __package__ in (None, ""):  # run as a script: make `tools` importable
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import claims_evidence as ce  # noqa: E402
from tools import claims_markdown as cm  # noqa: E402
from tools.claims_evidence import (  # noqa: E402
    EXIT_DEFECTS, EXIT_EMPTY, EXIT_OK, EXIT_PREREQUISITE, SYMLINK_MODE, SUBMODULE_MODE,
    Context, Prerequisite,
)

SCHEME_RE = cm.SCHEME_RE
LINE_ANCHOR_RE = re.compile(r"^L\d+(?:C\d+)?(?:-L\d+(?:C\d+)?)?$")
LINK_VALIDATED = ("file_target", "anchor", "image", "case_mismatch", "undefined_reference")
LINK_CATEGORIES = (*LINK_VALIDATED, "external_not_fetched", "unsupported")
BLOB_BATCH = 50  # Markdown files read at once; with the per-file cap this bounds memory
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
        self.hidden_defects = 0  # defects found but not listed (per-file cap): counted, never dropped
        self.hidden_sub = 0
        self.unsupported: list[dict[str, Any]] = []

    def count(self, file: str, category: str, n: int = 1) -> None:
        self.all[category] += n
        if file in self.changed:
            self.sub[category] += n

    def hide_defects(self, file: str, n: int, category: str, noun: str) -> None:
        """Defects beyond the per-file listing cap: one summary warning, the full count in defect_count."""
        self.hidden_defects += n
        if file in self.changed:
            self.hidden_sub += n
        self.finding(file, 0, "warning", "findings_truncated", category,
                     f"{n} more {noun} in this file are counted in defect_count but not listed")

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
        "defect_count": sum(1 for f in tally.findings if f["severity"] == "defect" and f["changed_file"]) + tally.hidden_sub,
        "warning_count": sum(1 for f in tally.findings if f["severity"] == "warning" and f["changed_file"]),
        "unsupported_count": sum(1 for u in tally.unsupported if u["changed_file"]),
        "files": changed_files,
    }


# -------------------------------------------------------------------- link checking

def decode_destination(raw: str) -> tuple[str, str, str | None, bool]:
    """-> (path before percent-decoding, decoded path, decoded fragment or None, has fragment marker)."""
    path, marker, frag = raw.strip().partition("#")  # the parser already removed escapes and entities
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


class LinkChecker:
    def __init__(self, ctx: Context, tally: Tally, parser: Any):
        self.ctx, self.tally, self.parser = ctx, tally, parser
        self.tree = ctx.tree()
        self._docs: dict[str, tuple[list[str], bool]] = {}

    def doc_anchors(self, path: str) -> tuple[list[str], bool]:
        if path not in self._docs:
            doc = next(doc for _, doc in parse_files(self.ctx, [path], self.parser))
            if isinstance(doc, cm.Unreadable):
                self._docs[path] = ([], True)
            else:
                self._docs[path] = (doc.slugs, doc.anchors_unprovable)
        return self._docs[path]

    def check(self, file: str, item: cm.LinkItem) -> None:
        t = self.tally
        if item.problem == "undefined_reference":
            t.count(file, "undefined_reference")
            t.finding(file, item.line, "defect", "undefined_reference", "undefined_reference", item.detail)
            return
        if item.problem:  # anything else the parser could not turn into a checkable link
            t.unsupported_item(file, item.line, item.problem, item.detail)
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

    def check_fragment(self, file: str, item: cm.LinkItem, category: str, target: str, frag: str,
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
    notes = scope_note(args, unmatched, tally, record)
    record["findings"] = tally.findings
    pop = record["population"]
    observed_counts = {**pop["by_category"], "total": pop["total_found"], "validated": pop["count"]}
    record["claimed_comparison"] = ce.compare_claims(args.claimed, observed_counts)
    defects = sum(1 for f in tally.findings if f["severity"] == "defect") + tally.hidden_defects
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
    return ce.finalize(record, status, observed, hidden_defects=tally.hidden_defects)


def parse_files(ctx: Context, files: list[str], parser: Any) -> Iterator[tuple[str, cm.ParsedDoc | cm.Unreadable]]:
    """Parsed files in order. Sizes come from the tree, so an oversized file is never read,
    and at most BLOB_BATCH files of at most MAX_FILE_BYTES are in memory at once."""
    entries = ctx.tree().entries
    for start in range(0, len(files), BLOB_BATCH):
        batch = files[start:start + BLOB_BATCH]
        blobs = ctx.read_blobs([entries[f].sha for f in batch if entries[f].size <= cm.MAX_FILE_BYTES])
        for file in batch:
            blob = blobs.get(entries[file].sha)
            yield file, cm.Unreadable("file_too_large") if blob is None else cm.parse_markdown(parser, blob)


def contains(ctx: Context, sha: str, needle: bytes) -> bool:
    """Whether a blob of any size contains `needle`, without holding the blob in memory."""
    tail = b""
    with contextlib.closing(ctx.stream_blob(sha)) as chunks:
        for chunk in chunks:
            if needle in tail + chunk:
                return True
            tail = (tail + chunk)[-(len(needle) - 1):]
    return False


def blob_prefix(ctx: Context, sha: str, size: int) -> bytes:
    prefix = b""
    with contextlib.closing(ctx.stream_blob(sha)) as chunks:
        for chunk in chunks:
            prefix += chunk
            if len(prefix) >= size:
                break
    return prefix[:size]


def scan_files(ctx: Context, files: list[str], tally: Tally, parser: Any,
               per_file: Callable[[str, cm.ParsedDoc], None]) -> None:
    for file, doc in parse_files(ctx, files, parser):
        if isinstance(doc, cm.Unreadable):
            tally.unsupported_item(file, 0, doc.reason, "file was not parsed")
            continue
        for line, reason, detail in doc.notes:
            tally.unsupported_item(file, line, reason, detail)
        per_file(file, doc)


def markdown_record(name: str, ctx: Context, args: argparse.Namespace) -> tuple[dict[str, Any], list[str], list[str], set[str]]:
    record = ce.new_record(name, ctx)
    files, unmatched = markdown_files(ctx, args.paths)
    changed = set(ctx.changed_files()) & set(files)
    record["check_config"] = {"scope": "paths" if args.paths else "all_markdown_at_head", "paths": args.paths or [],
                              "unmatched_paths": unmatched}
    return record, files, unmatched, changed


def run_md_links(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    record, files, unmatched, changed = markdown_record("md-links", ctx, args)
    tally = Tally(LINK_CATEGORIES, LINK_VALIDATED, changed)
    checker = LinkChecker(ctx, tally, args.parser)

    def per_file(file: str, doc: cm.ParsedDoc) -> None:
        for line, reason, detail in doc.footnote_notes:
            tally.unsupported_item(file, line, reason, detail)
        for item in doc.links:
            checker.check(file, item)
        if doc.hidden_link_defects:
            tally.count(file, "undefined_reference", doc.hidden_link_defects)
            tally.hide_defects(file, doc.hidden_link_defects, "undefined_reference", "undefined references")

    scan_files(ctx, files, tally, args.parser, per_file)
    return finish_markdown(record, tally, "link", files, args, "links", unmatched)


def run_md_tables(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    record, files, unmatched, changed = markdown_record("md-tables", ctx, args)
    tally = Tally(TABLE_CATEGORIES, TABLE_VALIDATED, changed)

    def per_file(file: str, doc: cm.ParsedDoc) -> None:
        for table in doc.tables:
            tally.count(file, table.verdict)
            for line, rule, detail in table.findings:
                tally.finding(file, line, "defect", rule, table.verdict, detail)
        for line in doc.html_tables:
            tally.unsupported_item(file, line, "html_table", "HTML table is not checked")
        for line, reason, detail in [*doc.footnote_notes, *doc.table_notes]:
            tally.unsupported_item(file, line, reason, detail)
        if doc.hidden_table_defects:
            tally.hide_defects(file, doc.hidden_table_defects, "table", "table row defects")

    scan_files(ctx, files, tally, args.parser, per_file)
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


WHITESPACE_ERROR = "(?:trailing whitespace|space before tab in indent|indent with spaces|tab in indent)"
CHECK_MESSAGE_RE = re.compile(
    rf"(?s)(?P<path>.+):(?P<line>\d+): (?:(?P<echoed>{WHITESPACE_ERROR}(?:, {WHITESPACE_ERROR})*)\."
    r"|(?P<plain>leftover conflict marker|new blank line at EOF)\.?)")


def parse_check_output(raw: bytes, known: set[str], ignored: set[str] = frozenset()) -> tuple[list[tuple[str, int, str]], int, int]:
    """Whitespace findings from `git diff --check`, read in sequence.

    A whitespace message is always followed by one line that echoes the offending content
    behind a "+"; the other two messages stand alone. The echoed line is consumed as content
    and never read as a message, so repository content cannot forge a finding, even for a
    file whose name starts with "+". Lines end at a newline only (content may hold U+2028).
    Returns (findings, lines that do not fit this sequence or name no known path, hits on
    ignored paths)."""
    findings: list[tuple[str, int, str]] = []
    unparsed = ignored_hits = 0
    lines = iter(raw.removesuffix(b"\n").split(b"\n") if raw else [])
    for line in lines:
        m = CHECK_MESSAGE_RE.fullmatch(line.decode("utf-8", "replace"))
        if m is None:
            unparsed += 1
            continue
        if m["echoed"] and not next(lines, b"").startswith(b"+"):
            unparsed += 1
        if m["path"] in known:
            findings.append((m["path"], int(m["line"]), m["echoed"] or m["plain"]))
        elif m["path"] in ignored:
            ignored_hits += 1
        else:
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
            if entry is None or b"\0" in blob_prefix(ctx, entry.sha, 8000):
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
    attr_files = sorted(p for p in gitattributes if contains(ctx, tree.entries[p].sha, b"whitespace"))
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


MARKDOWN_COMMANDS = ("md-links", "md-tables")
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
        parser_version = None
        if args.command in MARKDOWN_COMMANDS:  # diff-check never needs the parser
            args.parser, parser_version = cm.load_parser()
        ce.open_context(ctx, need_attr_source=args.command == "diff-check")
        if parser_version:
            ctx.versions["markdown-it-py"] = parser_version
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
