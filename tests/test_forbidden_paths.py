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


if __name__ == "__main__":
    unittest.main()
