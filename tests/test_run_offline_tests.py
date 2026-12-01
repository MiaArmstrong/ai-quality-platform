import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import run_offline_tests  # noqa: E402

PASSING = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(True)\n"
FAILING = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.fail('x')\n"
SKIPPED = "import unittest\n@unittest.skip('why-skipped')\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n"
XFAIL = (
    "import unittest\nclass T(unittest.TestCase):\n"
    "    @unittest.expectedFailure\n    def test_a(self):\n        self.fail('x')\n"
)


def _run(files, min_tests=1, results=False):
    """Run the helper on temp test files. Returns (exit_code, printed_output, results_record)."""
    out = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp:
        for name, body in files.items():
            Path(tmp, name).write_text(body, encoding="utf-8")
        rf = Path(tmp, "results.json") if results else None
        try:
            code = run_offline_tests.run(
                Path(tmp), Path(tmp), min_tests, stream=io.StringIO(), out=out, results_file=rf
            )
        finally:
            for name in files:  # discovery caches modules by name; keep runs isolated
                sys.modules.pop(Path(name).stem, None)
        record = json.loads(rf.read_text()) if rf and rf.exists() else None
    return code, out.getvalue(), record


class RunTests(unittest.TestCase):
    def test_zero_discovered_tests_fails(self):
        code, out, _ = _run({})
        self.assertEqual(code, 2)
        self.assertIn("executed=0", out)
        self.assertIn("GUARD FAILURE", out)

    def test_zero_min_tests_is_clamped_to_one(self):
        self.assertEqual(_run({}, min_tests=0)[0], 2)

    def test_passing_suite_prints_summary_and_succeeds(self):
        code, out, _ = _run({"test_ok.py": PASSING})
        self.assertEqual(code, 0)
        self.assertIn("TEST SUMMARY: ran=1 executed=1 skipped=0 expected_failures=0", out)
        self.assertNotIn("GUARD FAILURE", out)

    def test_failing_test_returns_one(self):
        code, out, _ = _run({"test_bad.py": FAILING})
        self.assertEqual(code, 1)
        self.assertIn("failed=1", out)

    def test_below_minimum_fails(self):
        code, out, _ = _run({"test_ok.py": PASSING}, min_tests=2)
        self.assertEqual(code, 2)
        self.assertIn("GUARD FAILURE: executed 1 tests, expected at least 2", out)

    def test_all_skipped_does_not_satisfy_floor_and_skip_is_reported(self):
        code, out, _ = _run({"test_skip.py": SKIPPED})
        self.assertEqual(code, 2)
        self.assertIn("ran=1 executed=0 skipped=1", out)
        self.assertIn("SKIPPED: test_skip.T.test_a: why-skipped", out)

    def test_expected_failure_is_not_executed(self):
        code, out, _ = _run({"test_x.py": XFAIL})
        self.assertEqual(code, 2)
        self.assertIn("ran=1 executed=0 skipped=0 expected_failures=1", out)

    def test_floor_counts_only_executed(self):
        code, out, _ = _run({"test_ok.py": PASSING, "test_skip.py": SKIPPED}, min_tests=2)
        self.assertEqual(code, 2)
        self.assertIn("ran=2 executed=1 skipped=1", out)

    def test_note_when_executed_exceeds_floor(self):
        code, out, _ = _run({"test_ok.py": PASSING}, min_tests=1)
        self.assertEqual(code, 0)
        self.assertNotIn("NOTE", out)
        two = PASSING + "    def test_b(self):\n        pass\n"
        code, out, _ = _run({"test_two.py": two}, min_tests=1)
        self.assertEqual(code, 0)
        self.assertIn("NOTE: executed 2 > MIN_TESTS 1", out)

    def test_results_file_contents(self):
        code, _, rec = _run({"test_ok.py": PASSING}, results=True)
        self.assertEqual(code, 0)
        self.assertEqual(rec["successful"], True)
        self.assertEqual((rec["ran"], rec["executed"], rec["skipped"]), (1, 1, 0))

    def test_results_file_records_failure(self):
        _, _, rec = _run({"test_bad.py": FAILING}, results=True)
        self.assertEqual(rec["successful"], False)
        self.assertEqual(rec["failed"], 1)


class CheckResultsTests(unittest.TestCase):
    def _check(self, content, min_tests=1):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp, "r.json")
            if content is not None:
                p.write_text(content, encoding="utf-8")
            code = run_offline_tests.check_results(p, min_tests, out=out)
        return code, out.getvalue()

    def test_missing_file_fails(self):
        code, out = self._check(None)
        self.assertEqual(code, 2)
        self.assertIn("missing", out)

    def test_unsuccessful_run_fails(self):
        code, out = self._check(json.dumps({"successful": False, "executed": 99}))
        self.assertEqual(code, 2)
        self.assertIn("unsuccessful", out)

    def test_below_floor_fails(self):
        code, out = self._check(json.dumps({"successful": True, "executed": 3}), min_tests=5)
        self.assertEqual(code, 2)
        self.assertIn("executed=3", out)

    def test_garbage_fails(self):
        self.assertEqual(self._check("not json")[0], 2)
        self.assertEqual(self._check("{}")[0], 2)

    def test_valid_file_passes(self):
        code, out = self._check(json.dumps({"successful": True, "executed": 5}), min_tests=5)
        self.assertEqual(code, 0)
        self.assertIn("RESULTS OK", out)


if __name__ == "__main__":
    unittest.main()
