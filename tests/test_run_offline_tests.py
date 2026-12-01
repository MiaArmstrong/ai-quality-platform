import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import run_offline_tests  # noqa: E402


def _run(files: dict[str, str], min_tests: int = 1):
    with tempfile.TemporaryDirectory() as tmp:
        for name, body in files.items():
            Path(tmp, name).write_text(body, encoding="utf-8")
        try:
            return run_offline_tests.run(Path(tmp), Path(tmp), min_tests, stream=io.StringIO())
        finally:
            for name in files:  # discovery caches modules by name; keep runs isolated
                sys.modules.pop(Path(name).stem, None)


PASSING = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(True)\n"
FAILING = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.fail('x')\n"
SKIPPED = "import unittest\n@unittest.skip('r')\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n"


class RunOfflineTestsGuardTests(unittest.TestCase):
    def test_zero_discovered_tests_fails(self):
        self.assertEqual(_run({}), 2)

    def test_zero_min_tests_is_clamped_to_one(self):
        self.assertEqual(_run({}, min_tests=0), 2)

    def test_passing_suite_succeeds(self):
        self.assertEqual(_run({"test_ok.py": PASSING}), 0)

    def test_failing_test_returns_one(self):
        self.assertEqual(_run({"test_bad.py": FAILING}), 1)

    def test_below_minimum_fails(self):
        self.assertEqual(_run({"test_ok.py": PASSING}, min_tests=2), 2)

    def test_all_skipped_counts_as_ran_but_reports_skips(self):
        # unittest counts skipped tests in testsRun; the skip count is printed.
        self.assertEqual(_run({"test_skip.py": SKIPPED}), 0)


if __name__ == "__main__":
    unittest.main()
