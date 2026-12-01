#!/usr/bin/env python3
"""Run the offline unittest suite and refuse a vacuous green.

Exit codes: 0 = suite passed and the test-count guard was satisfied,
1 = a test failed or errored, 2 = guard failure (too few tests ran).
Printed counts: tests run, skipped, failed, errored.
"""
from __future__ import annotations

import argparse
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# `python -m unittest` puts the cwd on sys.path; a script run does not.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def run(start_dir: Path, top_level_dir: Path | None, min_tests: int, stream=None) -> int:
    stream = stream or sys.stderr
    if min_tests < 1:
        min_tests = 1  # zero tests can never be a pass
    suite = unittest.defaultTestLoader.discover(
        str(start_dir), top_level_dir=str(top_level_dir) if top_level_dir else None
    )
    result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    ran, skipped = result.testsRun, len(result.skipped)
    failed, errored = len(result.failures), len(result.errors)
    print(f"TEST SUMMARY: ran={ran} skipped={skipped} failed={failed} errored={errored}")
    for test, reason in result.skipped:
        print(f"SKIPPED: {test.id()}: {reason}")
    if not result.wasSuccessful():
        return 1
    if ran < min_tests:
        print(f"GUARD FAILURE: ran {ran} tests, expected at least {min_tests}.")
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-dir", type=Path, default=ROOT / "tests")
    parser.add_argument("--min-tests", type=int, default=1)
    args = parser.parse_args(argv)
    # Mirror `python -m unittest discover -s tests`: tests dir is the top level.
    return run(args.start_dir, args.start_dir, args.min_tests)


if __name__ == "__main__":
    sys.exit(main())
