#!/usr/bin/env python3
"""Run the offline unittest suite and refuse a vacuous green.

Run mode (default): discover and run tests, print a summary, and write a results
JSON (--results-file) only after the run completes.
Check mode (--check-results FILE): fail unless FILE exists and records a
successful run with executed >= --min-tests. A test process that exits early
(e.g. os._exit(0)) never writes the file, so the check step fails.

executed = ran - skipped - expected_failures. The floor applies to executed
tests, so skipped or expected-failure tests cannot satisfy it.

Exit codes: 0 = ok, 1 = a test failed or errored, 2 = guard failure (executed
tests below the floor, or results file missing/invalid/unsuccessful).
"""
from __future__ import annotations

import argparse
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# `python -m unittest` puts the cwd on sys.path; a script run does not.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SUMMARY_KEYS = (
    "ran", "executed", "skipped", "expected_failures",
    "unexpected_successes", "failed", "errored",
)


def run(start_dir, top_level_dir, min_tests, stream=None, out=None, results_file=None) -> int:
    """Run discovery. `stream` receives unittest's verbose log, `out` the summary."""
    stream = stream or sys.stderr
    out = out or sys.stdout
    min_tests = max(min_tests, 1)  # zero tests can never be a pass
    if results_file:
        Path(results_file).unlink(missing_ok=True)  # never trust a stale file
    suite = unittest.defaultTestLoader.discover(
        str(start_dir), top_level_dir=str(top_level_dir) if top_level_dir else None
    )
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    counts = {
        "ran": result.testsRun,
        "skipped": len(result.skipped),
        "expected_failures": len(result.expectedFailures),
        "unexpected_successes": len(result.unexpectedSuccesses),
        "failed": len(result.failures),
        "errored": len(result.errors),
    }
    counts["executed"] = counts["ran"] - counts["skipped"] - counts["expected_failures"]
    print("TEST SUMMARY: " + " ".join(f"{k}={counts[k]}" for k in SUMMARY_KEYS), file=out)
    for test, reason in result.skipped:
        print(f"SKIPPED: {test.id()}: {reason}", file=out)
    successful = result.wasSuccessful()
    code = 0
    if not successful:
        code = 1
    elif counts["executed"] < min_tests:
        print(f"GUARD FAILURE: executed {counts['executed']} tests, expected at least {min_tests}.", file=out)
        code = 2
    elif counts["executed"] > min_tests:
        print(f"NOTE: executed {counts['executed']} > MIN_TESTS {min_tests}; consider raising the floor.", file=out)
    if results_file:
        record = dict(counts, successful=successful, min_tests=min_tests)
        Path(results_file).write_text(json.dumps(record), encoding="utf-8")
    return code


def check_results(results_file, min_tests, out=None) -> int:
    out = out or sys.stdout
    min_tests = max(min_tests, 1)
    path = Path(results_file)
    if not path.is_file():
        print(f"GUARD FAILURE: results file {path} missing; the test run did not complete.", file=out)
        return 2
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        successful, executed = record["successful"], int(record["executed"])
    except (ValueError, KeyError, TypeError) as exc:
        print(f"GUARD FAILURE: results file unreadable: {exc!r}", file=out)
        return 2
    if successful is not True:
        print("GUARD FAILURE: results file records an unsuccessful run.", file=out)
        return 2
    if executed < min_tests:
        print(f"GUARD FAILURE: results record executed={executed}, expected at least {min_tests}.", file=out)
        return 2
    print(f"RESULTS OK: executed={executed} min_tests={min_tests}", file=out)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--start-dir", type=Path, default=ROOT / "tests")
    parser.add_argument("--min-tests", type=int, default=1)
    parser.add_argument("--results-file", type=Path)
    parser.add_argument("--check-results", type=Path, metavar="FILE")
    args = parser.parse_args(argv)
    if args.check_results:
        return check_results(args.check_results, args.min_tests)
    # Mirror `python -m unittest discover -s tests`: tests dir is the top level.
    return run(args.start_dir, args.start_dir, args.min_tests, results_file=args.results_file)


if __name__ == "__main__":
    sys.exit(main())
