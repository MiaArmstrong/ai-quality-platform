"""Hardening tests for tools/reproduce_claims.py (issue #14, verifier findings B1-B5, R1-R9, A1-A7).

Each test fails against the previous implementation or against a targeted mutation of
the fix (see the mutation table in the change report).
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

from tests.claims_support import LABEL, SyntheticRepo, pr_repo, run_check, run_tool
from tests.test_reproduce_claims import RepoTestCase, cats
from tools import claims_evidence as ce
from tools import claims_markdown as cm
from tools import reproduce_claims as rc

GOOD = "[ok](README.md)\n\n"
BROKEN = "\n[broken](missing.md)\n"


def rules(rec, severity="defect"):
    return sorted(f["rule"] for f in rec["findings"] if f["severity"] == severity)


def unsupported_reasons(rec):
    return sorted(u["reason"] for u in rec["unsupported"])


class DiffAttributeTests(RepoTestCase):
    """B1: population and check must see the same (head) attributes."""

    def test_population_uses_head_attributes_when_the_worktree_is_on_base(self):
        repo, base, head = self.make({"README.md": "x\n"}, {"a.md": "a \nb\n", ".gitattributes": "a.md -diff\n"})
        repo.git("checkout", "-q", "--detach", base)
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertNotIn("a.md", rec["population"]["files"], "head says -diff, so a.md is not in the checked population")
        self.assertEqual(["diff_attribute_disables_check"], [u["reason"] for u in rec["unsupported"]])
        self.assertEqual(1, rec["population"]["count"], "only .gitattributes itself was checked")
        self.assertEqual(0, code)

    def test_untracked_worktree_diff_attribute_cannot_remove_a_file_from_the_population(self):
        repo, base, head = self.make({"README.md": "x\n"}, {"a.md": "a \nb\n"})
        repo.write({".gitattributes": "*.md -diff\n"})
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(1, code)
        self.assertEqual(["a.md"], rec["population"]["files"])
        self.assertEqual([("a.md", 1)], [(f["file"], f["line"]) for f in rec["findings"] if f["severity"] == "defect"])


class CheckOutputTests(RepoTestCase):
    """B2: positional parsing and fail-closed behaviour."""

    def test_paths_starting_with_plus_or_space_are_still_reported(self):
        for name in ("+page.md", " lead.md"):
            with self.subTest(name=name):
                code, rec = self.diff({"README.md": "x\n"}, {name: "bad   \nok\n"})
                self.assertEqual(1, code)
                self.assertEqual([(name, 1)], [(f["file"], f["line"]) for f in rec["findings"]])

    def test_unicode_line_separator_in_content_cannot_forge_a_finding(self):
        code, rec = self.diff({"README.md": "x\n"}, {"evil.md": "clean\n", "a.md": "x\u2028evil.md:3: trailing whitespace. \n"})
        self.assertEqual(1, code)
        self.assertEqual([("a.md", 1)], [(f["file"], f["line"]) for f in rec["findings"]])

    def _patched_check(self, repo, base, head, returncode, stdout):
        original = ce.Git.run

        def fake(self, args, ok=(0,), input=None):
            if "--check" in args:
                return subprocess.CompletedProcess(args, returncode, stdout, b"")
            return original(self, args, ok=ok, input=input)

        with mock.patch.object(ce.Git, "run", fake):
            return run_check(repo, "diff-check", base, head)

    def test_echoed_content_cannot_forge_a_finding_for_a_plus_named_file(self):
        repo, base, head = self.make({"README.md": "ok\n"}, {
            "+page.md": "clean\n", "other.txt": "page.md:99: trailing whitespace. \n"})
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual((1, 1), (code, rec["defect_count"]))
        self.assertEqual([("other.txt", 1)], [(f["file"], f["line"]) for f in rec["findings"] if f["severity"] == "defect"])

    def test_every_message_shape_git_prints_is_read_in_sequence(self):
        repo, base, head = self.make({"README.md": "ok\n"}, {
            "+a.txt": "x \n", "conflict.txt": "<<<<<<< x \nq \n=======\nz\n>>>>>>> b\n", "crlf.txt": "one\r\n",
            "eof.txt": "x\n\n\n", "mixed.txt": "  \tm \n \t\n", "no-newline.txt": "end "})
        code, rec = run_check(repo, "diff-check", base, head)
        found = sorted((f["file"], f["line"], f["detail"]) for f in rec["findings"] if f["severity"] == "defect")
        trailing, marker, blank = "trailing whitespace", "leftover conflict marker", "new blank line at EOF"
        self.assertEqual(sorted([
            ("+a.txt", 1, trailing), ("conflict.txt", 1, marker), ("conflict.txt", 1, trailing), ("conflict.txt", 2, trailing),
            ("conflict.txt", 3, marker), ("conflict.txt", 5, marker), ("crlf.txt", 1, trailing), ("eof.txt", 2, blank),
            ("mixed.txt", 1, f"{trailing}, space before tab in indent"), ("mixed.txt", 2, trailing), ("mixed.txt", 2, blank),
            ("no-newline.txt", 1, trailing)]), found)
        self.assertEqual(1, code)

    def test_a_message_without_its_echoed_line_is_unparsed(self):
        self.assertEqual(([("a", 1, "trailing whitespace")], 1, 0), rc.parse_check_output(b"a:1: trailing whitespace.\n", {"a"}))
        self.assertEqual(([], 1, 0), rc.parse_check_output(b"+stray content\n", {"a"}))
        self.assertEqual(([], 0, 0), rc.parse_check_output(b"", {"a"}))

    def test_check_rc2_with_nothing_parsed_fails_closed(self):
        repo, base, head = self.make({"README.md": "x\n"}, {"b.md": "bad   \n"})
        code, rec = self._patched_check(repo, base, head, 2, b"\xff unparseable\n")
        self.assertEqual((2, "check_output_unparsed"), (code, rec["missing_prerequisite"]))

    def test_check_rc0_with_findings_and_unattributable_lines_fail_closed(self):
        repo, base, head = self.make({"README.md": "x\n"}, {"b.md": "bad   \n"})
        code, rec = self._patched_check(repo, base, head, 0, b"b.md:1: trailing whitespace.\n+bad   \n")
        self.assertEqual((2, "check_output_unparsed"), (code, rec["missing_prerequisite"]))
        code, rec = self._patched_check(repo, base, head, 2, b'"quoted\\nname.md":1: trailing whitespace.\n')
        self.assertEqual((2, "check_output_unparsed"), (code, rec["missing_prerequisite"]))


class NonRegularEntryTests(RepoTestCase):
    """B4: submodule and symlink entries are unsupported, not a green PR."""

    def special_pr(self, mode, extra=None):
        repo = SyntheticRepo()
        self.addCleanup(repo.close)
        base = repo.commit({"README.md": "x\n"})
        repo.add_special_entry("s", mode)
        if extra:
            repo.write(extra)
            repo.git("add", *extra)
        return repo, base, repo.commit_staged()

    def test_submodule_only_and_symlink_only_prs_are_empty_populations(self):
        for mode, reason in (("160000", "submodule_entry"), ("120000", "symlink_entry")):
            with self.subTest(mode=mode):
                repo, base, head = self.special_pr(mode)
                code, rec = run_check(repo, "diff-check", base, head)
                self.assertEqual(3, code)
                self.assertEqual([reason], unsupported_reasons(rec))
                self.assertEqual(0, rec["population"]["count"])

    def test_special_entries_next_to_text_are_not_counted_as_lines(self):
        repo, base, head = self.special_pr("160000", {"t.md": "one\ntwo\n"})
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(0, code)
        self.assertEqual(2, rec["population"]["count"])
        self.assertEqual(["submodule_entry"], unsupported_reasons(rec))


class GitExecutableTests(RepoTestCase):
    """B5: git comes from absolute PATH entries outside the checkout."""

    def fake(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        exe = directory / ("git.exe" if os.name == "nt" else "git")
        exe.write_text("not a real git\n", encoding="utf-8")
        exe.chmod(0o755)
        return exe

    def test_resolution_skips_cwd_relative_and_in_repo_entries(self):
        repo, base, head = self.make({"README.md": "x\n"}, {"b.md": "y\n"})
        planted_repo = self.fake(repo.path / "bin")
        cwd_dir = Path(tempfile.mkdtemp(prefix="claims-cwd-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(cwd_dir, ignore_errors=True))
        planted_cwd = self.fake(cwd_dir)
        good = self.fake(Path(tempfile.mkdtemp(prefix="claims-good-")))
        self.addCleanup(lambda: __import__("shutil").rmtree(good.parent, ignore_errors=True))
        path = os.pathsep.join(["", ".", "relative/bin", str(planted_repo.parent), str(cwd_dir), str(good.parent)])
        previous = os.getcwd()
        os.chdir(cwd_dir)
        self.addCleanup(os.chdir, previous)
        with mock.patch.dict(os.environ, {"PATH": path}):
            self.assertEqual(str(good), ce.git_executable(str(repo.path)))
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join(["", ".", "relative/bin", str(planted_repo.parent), str(cwd_dir)])}):
            with self.assertRaises(ce.Prerequisite) as cm:
                ce.git_executable(str(repo.path))
        self.assertEqual("git_not_found", cm.exception.code)
        self.assertNotEqual(planted_cwd, good)

    def test_a_planted_git_in_the_current_directory_is_never_run(self):
        repo, base, head = self.make({"README.md": "x\n"}, {"b.md": "y\n"})
        if os.name == "nt":  # CreateProcess consults the current directory for a bare "git"
            import shutil
            shutil.copy(sys.executable, repo.path / "git.exe")
        else:
            self.fake(repo.path)
        previous = os.getcwd()
        os.chdir(repo.path)
        self.addCleanup(os.chdir, previous)
        # Windows skips the current directory when this variable is set; the test must not depend on that
        with mock.patch.dict(os.environ):
            os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)
            code, rec = run_check(repo, "md-links", base, head)
        self.assertIsNone(rec["missing_prerequisite"], rec["observed_result"])
        self.assertIn(code, (0, 3))

    def test_every_git_invocation_uses_an_absolute_executable(self):
        repo, base, head = self.make({"README.md": "[x](README.md)\n"}, {"b.md": "y   \n"})
        seen = []
        real = subprocess.run

        def spy(argv, *a, **k):
            seen.append(argv[0])
            return real(argv, *a, **k)

        with mock.patch("tools.claims_evidence.subprocess.run", spy):
            for command in ("md-links", "md-tables", "diff-check"):
                run_check(repo, command, base, head)
        self.assertTrue(seen)
        self.assertTrue(all(os.path.isabs(p) and Path(p).stem.lower() == "git" for p in seen), set(seen))


class EnvironmentHardeningTests(RepoTestCase):
    def test_environment_disables_replace_objects_lazy_fetch_and_protocols(self):
        env = ce.git_environment()
        self.assertEqual("1", env["GIT_NO_REPLACE_OBJECTS"])
        self.assertEqual("1", env["GIT_NO_LAZY_FETCH"])
        self.assertEqual("", env["GIT_ALLOW_PROTOCOL"])

    def test_replace_refs_cannot_hide_a_defect(self):
        repo, base, head = self.make({"README.md": "x\n"}, {"a.md": "a \nb\n"})
        good = repo.git("hash-object", "-w", "--stdin", input=b"a\nb\n")
        repo.git("replace", repo.git("rev-parse", head + ":a.md"), good)
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(1, code)

    def test_partial_clone_is_refused_without_fetching_or_running_config_commands(self):
        repo, base, head = self.make({"README.md": "# Ok\n"}, {"a.md": "[x](README.md)\n\nbad \n"})
        repo.git("config", "uploadpack.allowFilter", "true")
        repo.git("config", "uploadpack.allowAnySHA1InWant", "true")
        clone = repo.path.parent / "partial"
        subprocess.run(["git", "clone", "-q", "--no-checkout", "--filter=blob:none", repo.path.as_uri(), str(clone)],
                       env=repo.env, check=True, capture_output=True)
        marker = repo.path.parent / "PWNED"
        repo.git("config", "remote.origin.uploadpack", f"touch '{marker.as_posix()}'; git-upload-pack", cwd=clone)

        def object_files():
            return sorted(p.relative_to(clone).as_posix() for p in (clone / ".git/objects").rglob("*") if p.is_file())

        before = object_files()
        for command in ("md-links", "diff-check"):
            code, out, _ = run_tool([command, "--repository", LABEL, "--base", base, "--head", head,
                                     "--repo", str(clone), "--json"])
            self.assertEqual(2, code)
            self.assertEqual("partial_clone", json.loads(out)["missing_prerequisite"])
        self.assertEqual(before, object_files(), "no object may be fetched")
        self.assertFalse(marker.exists(), "a repo-local command must not run")


class RelativeAndRenameTests(RepoTestCase):
    def test_diff_relative_config_does_not_narrow_the_check_from_a_subdirectory(self):
        repo, base, head = self.make({"README.md": "x\n", "sub/x.txt": "x\n"}, {"top.md": "bad   \n", "sub/y.txt": "ok\n"})
        repo.git("config", "diff.relative", "true")
        code, out, _ = run_tool(["diff-check", "--repository", LABEL, "--base", base, "--head", head,
                                 "--repo", str(repo.path / "sub"), "--json"])
        rec = json.loads(out)
        self.assertEqual(1, code, rec["observed_result"])
        self.assertEqual(["sub/y.txt", "top.md"], rec["population"]["files"])

    def test_diff_relative_config_does_not_hide_changed_markdown_files(self):
        repo, base, head = self.make({"README.md": "x\n", "sub/x.txt": "x\n"}, {"top.md": BROKEN})
        repo.git("config", "diff.relative", "true")
        code, out, _ = run_tool(["md-links", "--repository", LABEL, "--base", base, "--head", head,
                                 "--repo", str(repo.path / "sub"), "--json"])
        rec = json.loads(out)
        self.assertEqual(["top.md"], rec["changed_subset"]["files"])
        self.assertEqual(1, rec["changed_subset"]["defect_count"])

    def test_pure_rename_is_not_reported_as_added_whitespace(self):
        body = "".join(f"line {i}   \n" for i in range(10)) + "end\n"
        repo, base, head = self.make({"old.md": body}, {"old.md": None, "new.md": body})
        repo.git("config", "diff.renames", "false")  # the tool must not depend on this default
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertEqual(3, code, "a pure rename adds no lines")
        self.assertEqual([], rec["findings"])
        self.assertEqual(0, rec["population"]["count"])

    def test_rename_with_an_edit_counts_only_the_added_line(self):
        body = "".join(f"line {i}\n" for i in range(10))
        code, rec = self.diff({"old.md": body}, {"old.md": None, "new.md": body + "added   \n"})
        self.assertEqual(1, code)
        self.assertEqual(1, rec["population"]["count"])
        self.assertEqual([("new.md", 11)], [(f["file"], f["line"]) for f in rec["findings"]])

    def test_renamed_markdown_is_part_of_the_changed_subset(self):
        body = "".join(f"line {i}\n" for i in range(10)) + "[a](README.md)\n"
        repo, base, head = self.make({"README.md": "x\n", "old.md": body}, {"old.md": None, "new.md": body})
        repo.git("config", "diff.renames", "false")
        code, rec = run_check(repo, "md-links", base, head)
        self.assertEqual(["new.md"], rec["changed_subset"]["files"])


class AttributeOverrideTests(RepoTestCase):
    """R1: a PR must not be able to switch off its own check silently."""

    def override_names(self, rec):
        return sorted((o["file"], o["attribute"], o["value"]) for o in rec["check_config"]["attribute_overrides"])

    def test_whitespace_attribute_is_recorded_and_stated(self):
        code, rec = self.diff({"README.md": "x\n"}, {"b.md": "bad   \n", ".gitattributes": "*.md -whitespace\n"})
        self.assertEqual(0, code)
        self.assertIn(("b.md", "whitespace", "unset"), self.override_names(rec))
        self.assertIn("attribute_overrides_check", rules(rec, "warning"))
        self.assertIn("attributes change the rules", rec["observed_result"])
        self.assertIn("attributes file changed by this PR: yes", rec["observed_result"])
        self.assertTrue(rec["check_config"]["attributes_changed_by_pr"])

    def test_conflict_marker_size_is_recorded(self):
        markers = "<<<<<<< a\nx\n=======\ny\n>>>>>>> b\n"
        code, rec = self.diff({"README.md": "x\n"}, {"a.md": markers})
        self.assertEqual(1, code, "default marker size is detected")
        code, rec = self.diff({"README.md": "x\n"}, {"a.md": markers, ".gitattributes": "*.md conflict-marker-size=50\n"})
        self.assertEqual(0, code)
        self.assertIn(("a.md", "conflict-marker-size", "50"), self.override_names(rec))

    def test_macro_that_unsets_whitespace_is_expanded_and_recorded(self):
        code, rec = self.diff({"README.md": "x\n"}, {"b.md": "bad   \n", ".gitattributes": "[attr]quiet -whitespace\n*.md quiet\n"})
        self.assertEqual(0, code)
        self.assertIn(("b.md", "whitespace", "unset"), self.override_names(rec))

    def test_diff_unset_text_file_is_not_labelled_binary(self):
        files = {"a.md": "a \nb\n", "real.bin": b"\x00\x01\x02", ".gitattributes": "a.md -diff\n"}
        code, rec = self.diff({"README.md": "x\n"}, files)
        reasons = {u["file"]: u["reason"] for u in rec["unsupported"]}
        self.assertEqual("diff_attribute_disables_check", reasons["a.md"])
        self.assertEqual("binary_file", reasons["real.bin"])
        self.assertIn(("a.md", "diff", "unset"), self.override_names(rec))

    def test_unchanged_committed_attributes_are_reported_as_not_changed_by_the_pr(self):
        repo, base, head = self.make({"README.md": "x\n", ".gitattributes": "*.md whitespace=trailing-space\n"}, {"b.md": "bad   \n"})
        code, rec = run_check(repo, "diff-check", base, head)
        self.assertFalse(rec["check_config"]["attributes_changed_by_pr"])
        self.assertIn(("b.md", "whitespace", "trailing-space"), self.override_names(rec))
        self.assertIn("attributes file changed by this PR: no", rec["observed_result"])


class MarkdownContainerTests(RepoTestCase):
    """B3 and R8: one construct must not blank the rest of a file."""

    def links(self, md, files=None):
        repo, base, head = self.make({"README.md": "# Ok\n"}, {"doc.md": md, **(files or {})})
        return run_check(repo, "md-links", base, head)

    def tables(self, md):
        repo, base, head = self.make({"README.md": "base\n"}, {"doc.md": md})
        return run_check(repo, "md-tables", base, head)

    def assertBrokenStillFound(self, md):
        code, rec = self.links(md)
        self.assertEqual(1, code, rec["observed_result"])
        self.assertEqual(["file_target_missing"], rules(rec))

    def test_constructs_that_used_to_blank_the_rest_of_the_file(self):
        cases = {
            "fence on a list-item line": GOOD + "- ```sh\n  code\n  ```\n" + BROKEN,
            "fence on an ordered list-item line": GOOD + "1. ```\n   code\n   ```\n" + BROKEN,
            "comment opener inside a code span": GOOD + "Use `<!-- marker` here.\n" + BROKEN,
            "escaped comment opener": GOOD + "Use \\<!-- here.\n" + BROKEN,
            "blockquote fence unclosed when the quote ends": GOOD + "> ```\n> code\n" + BROKEN,
            "list fence unclosed when the list ends": GOOD + "- item\n\n  ```\n  code\n\nafter list\n" + BROKEN,
            "fence-like line indented 4+ inside a paragraph": GOOD + "para\n      ```\n" + BROKEN,
        }
        for name, md in cases.items():
            with self.subTest(name):
                self.assertBrokenStillFound(md)

    def test_tables_after_the_same_constructs_are_still_checked(self):
        bad = "\n| a | b |\n|---|---|\n| x |\n"
        for name, md in {
            "list fence": "- ```\n  c\n  ```\n" + bad,
            "code span comment": "use `<!--` ok\n" + bad,
            "quote fence": "> ```\n> c\n" + bad,
        }.items():
            with self.subTest(name):
                code, rec = self.tables(md)
                self.assertEqual(1, code, rec["observed_result"])
                self.assertEqual(["body_row_cell_mismatch"], rules(rec))

    def test_list_fence_content_is_still_skipped(self):
        code, rec = self.links(GOOD + "- ```\n  [x](nope.md)\n  ```\n[ok](README.md)\n")
        self.assertEqual(0, code)
        self.assertEqual(2, cats(rec)["file_target"])

    def test_unterminated_constructs_at_eof_are_reported_never_silent(self):
        code, rec = self.links(GOOD + "```\n[hidden](missing.md)\n")
        self.assertEqual(["unterminated_fence"], unsupported_reasons(rec))
        self.assertEqual(1, [u["line"] for u in rec["unsupported"]][0] - 2)
        code, rec = self.links(GOOD + "<!--\n[hidden](missing.md)\n")
        self.assertEqual(["unterminated_html_comment"], unsupported_reasons(rec))
        code, rec = self.tables("| a |\n|---|\n| 1 |\n\n```\n| a | b |\n")
        self.assertEqual(["unterminated_fence"], unsupported_reasons(rec))

    def test_table_starting_on_a_list_item_line_is_a_table(self):
        code, rec = self.tables("- | a | b |\n  |---|---|\n  | 1 | 2 |\n" + "\n| c |\n|---|\n| 1 |\n")
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual([], unsupported_reasons(rec))
        self.assertEqual(2, cats(rec)["table"])

    def test_indented_code_inside_a_list_item_and_after_a_heading_is_code(self):
        md = GOOD + "- item\n\n      [in list code](missing.md)\n\n# H\n    [after heading](missing.md)\n"
        code, rec = self.links(md)
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual(1, cats(rec)["file_target"])

    def test_list_continuation_paragraph_links_are_real_links(self):
        code, rec = self.links(GOOD + "1. a\n\n   [kept](missing.md)\n")
        self.assertEqual(["file_target_missing"], rules(rec))

    def test_reference_definitions_split_over_lines_or_nested_in_lists(self):
        md = GOOD + "[x][r]\n\n[r]:\nREADME.md\n\n- see [y][s]\n\n  [s]: README.md\n"
        code, rec = self.links(md)
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual(3, cats(rec)["file_target"])

    def test_raw_text_html_blocks_are_literal_text_not_links(self):
        # <pre>, <script>, <style> and <textarea> content is literal text in CommonMark, like code
        code, rec = self.links(GOOD + "<pre>\n[a](missing.md)\n</pre>\n\n[kept](README.md)\n")
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual([], unsupported_reasons(rec))
        self.assertEqual(2, cats(rec)["file_target"])

    def test_headings_in_lists_and_quotes_and_top_fragment(self):
        md = GOOD + "- # In List\n\n> ## In Quote\n\n[a](#in-list) [b](#in-quote) [c](#top) [d](#TOP)\n"
        code, rec = self.links(md)
        self.assertEqual(0, code, rec["findings"])

    def test_slugs_lift_code_spans_before_stripping_markup(self):
        md = GOOD + "# `__init__` method\n\n# `List<int>`\n\n[a](#__init__-method) [b](#listint)\n"
        code, rec = self.links(md)
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual(2, cats(rec)["anchor"])

    def test_bare_urls_are_not_counted_as_links(self):
        code, rec = self.links(GOOD + "see https://example.com and www.example.com\n")
        self.assertEqual(1, rec["population"]["total_found"])


class ScopeAndInputTests(RepoTestCase):
    def test_scope_changed_subset_and_unmatched_globs_are_stated(self):
        repo, base, head = self.make({"README.md": "# Ok\n", "docs/old.md": "[x](gone.md)\n"}, {"docs/new.md": "[a](../README.md)\n"})
        code, rec = run_check(repo, "md-links", base, head, "--paths", "docs/*.md", "typo/*.md")
        self.assertEqual(["typo/*.md"], rec["check_config"]["unmatched_paths"])
        self.assertIn("scope narrowed by --paths docs/*.md, typo/*.md", rec["observed_result"])
        self.assertIn("glob matched nothing: typo/*.md", rec["observed_result"])
        self.assertIn("changed subset: 1 validated in 1 changed files, 0 defects", rec["observed_result"])
        self.assertEqual(["paths_glob_matched_nothing"], rules(rec, "warning"))
        self.assertEqual(1, code)

    def test_non_utf8_and_oversized_files_are_unsupported_not_skipped_silently(self):
        big = "x" * (cm.MAX_FILE_BYTES + 1)
        repo, base, head = self.make({"README.md": "# Ok\n"}, {
            "utf16.md": ("\ufeff" + BROKEN).encode("utf-16-le"), "big.md": big, "ok.md": "[a](README.md)\n"})
        code, rec = run_check(repo, "md-links", base, head)
        reasons = {u["file"]: u["reason"] for u in rec["unsupported"]}
        self.assertEqual({"utf16.md": "not_utf8", "big.md": "file_too_large"}, reasons)
        self.assertEqual(1, rec["population"]["count"])
        self.assertEqual(0, code)

    def test_diff_check_total_found_does_not_add_files_to_lines(self):
        code, rec = self.diff({"README.md": "x\n"}, {"t.md": "1\n2\n3\n", "b.bin": b"\x00\x01"})
        self.assertEqual({"added_line": 3, "file": 1, "unsupported": 1}, cats(rec))
        self.assertEqual(4, rec["population"]["total_found"])

    def test_labels_with_trailing_newline_or_path_shape_are_rejected(self):
        for bad in ("a/b\n", "Users/someone/repo", "home/x", "C:/x", "/a/b", "a//b", "a/b/c/d/e"):
            with self.subTest(label=bad):
                self.assertFalse(ce.valid_repository_label(bad), bad)
        for good in ("owner/name", "single", "a.b/c_d-e"):
            self.assertTrue(ce.valid_repository_label(good), good)

    def test_scheme_is_tested_before_percent_decoding_and_trailing_slash_names_a_directory(self):
        repo, base, head = self.make({"README.md": "# Ok\n", "dir/f.md": "x\n"},
                                     {"doc.md": "[a](foo%3Abar.md) [b](README.md/) [c](dir/) [d](https://example.com/%3A)\n"})
        code, rec = run_check(repo, "md-links", base, head)
        self.assertEqual(1, code)
        self.assertEqual(["file_target_missing", "file_target_missing"], rules(rec))
        self.assertEqual(1, cats(rec)["external_not_fetched"])


class ThreeDotTests(RepoTestCase):
    def test_three_dot_range_ignores_whitespace_the_base_branch_cleaned_up_after_the_fork(self):
        repo = SyntheticRepo()
        self.addCleanup(repo.close)
        fork = repo.commit({"a.md": "dirty   \n"})
        repo.git("checkout", "-q", "-b", "feature")
        feature = repo.commit({"f.md": "clean\n"})
        repo.git("checkout", "-q", "main")
        main_tip = repo.commit({"a.md": "clean\n"})
        two_dot = repo.git("diff", "--check", f"{main_tip}..{feature}", check=False, cwd=repo.path)
        self.assertIn("trailing whitespace", two_dot, "precondition: two dots WOULD report the old whitespace")
        code, rec = run_check(repo, "diff-check", main_tip, feature)
        self.assertEqual(0, code, rec["findings"])
        self.assertEqual(fork, rec["ran_in"]["merge_base"])
        self.assertEqual(["f.md"], rec["population"]["files"])


if __name__ == "__main__":
    unittest.main()
