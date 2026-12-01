import contextlib
import io
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import check_forbidden_paths as guard  # noqa: E402


def bad(paths):
    return [p for p, _ in guard.find_forbidden(paths)]


class ForbiddenPathsTests(unittest.TestCase):
    def test_empty_input_is_clean(self):
        self.assertEqual(guard.find_forbidden([]), [])

    def test_ordinary_paths_pass(self):
        self.assertEqual(bad(["README.md", "tools/a.py", "docs/x.md", ".gitignore"]), [])

    def test_portfolio_review_at_root_fails(self):
        self.assertEqual(bad(["README.md", ".portfolio-review/x.json"]), [".portfolio-review/x.json"])

    def test_portfolio_review_nested_fails(self):
        self.assertEqual(bad(["docs/.portfolio-review/x"]), ["docs/.portfolio-review/x"])

    def test_portfolio_review_deep_file_and_windows_separators_fail(self):
        self.assertEqual(len(bad([".portfolio-review/a/b/c.md", r"x\.portfolio-review\y"])), 2)

    def test_lookalike_names_pass(self):
        self.assertEqual(bad(["docs/portfolio-review/x", "a/.portfolio-review-notes.md"]), [])

    def test_env_files_fail_at_any_depth(self):
        self.assertEqual(
            bad([".env", ".env.local", "svc/.env", "svc/.env.production"]),
            [".env", ".env.local", "svc/.env", "svc/.env.production"],
        )

    def test_env_templates_pass(self):
        self.assertEqual(bad([".env.example", "svc/.env.template"]), [])

    def test_env_lookalikes_pass(self):
        self.assertEqual(bad(["environment.md", "docs/env.py", "x.env"]), [])

    def test_reasons_reported(self):
        (path, reason), = guard.find_forbidden([".portfolio-review/x.json"])
        self.assertIn("forbidden directory", reason)

    def test_current_repo_tracks_nothing_forbidden(self):
        paths = guard.tracked_files()
        self.assertTrue(paths)  # not vacuous
        self.assertEqual(guard.find_forbidden(paths), [])

    def test_case_variants_fail(self):
        self.assertEqual(
            len(bad([".Portfolio-Review/a", "docs/.PORTFOLIO-REVIEW/b", ".ENV", "svc/.Env.Local"])), 4
        )

    def test_case_variant_templates_pass(self):
        self.assertEqual(bad([".ENV.EXAMPLE"]), [])


def run_main(lister):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = guard.main(lister)
    return code, out.getvalue(), err.getvalue()


class MainExitCodeTests(unittest.TestCase):
    def test_clean_list_exits_0(self):
        code, out, _ = run_main(lambda: ["README.md", "tools/a.py"])
        self.assertEqual(code, 0)
        self.assertIn("none forbidden", out)

    def test_forbidden_exits_1_and_names_path(self):
        code, out, _ = run_main(lambda: ["README.md", ".portfolio-review/x.json"])
        self.assertEqual(code, 1)
        self.assertIn("FORBIDDEN: '.portfolio-review/x.json'", out)

    def test_empty_list_exits_2(self):
        code, _, err = run_main(lambda: [])
        self.assertEqual(code, 2)
        self.assertIn("vacuous", err)

    def test_listing_failure_exits_2(self):
        def boom():
            raise subprocess.CalledProcessError(128, "git")

        def missing():
            raise FileNotFoundError("git")

        self.assertEqual(run_main(boom)[0], 2)
        self.assertEqual(run_main(missing)[0], 2)

    def test_undecodable_name_does_not_crash(self):
        raw = b"docs/caf" + bytes([0xE9]) + b".md" + bytes(1) + b".portfolio-review/x" + bytes(1)
        text = raw.decode("utf-8", errors="surrogateescape")
        paths = [p for p in text.split(chr(0)) if p]
        self.assertEqual(len(paths), 2)
        code, out, _ = run_main(lambda: paths)
        self.assertEqual(code, 1)
        self.assertIn(".portfolio-review/x", out)
        self.assertEqual(run_main(lambda: [paths[0]])[0], 0)

    def test_real_lister_runs_in_repo(self):
        self.assertEqual(guard.main(), 0)


if __name__ == "__main__":
    unittest.main()
