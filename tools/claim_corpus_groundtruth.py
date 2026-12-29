#!/usr/bin/env python3
"""Record the pytest ground truth of every corpus case (issue #68 PR 2; local only, not run by CI).

For each case: copy repo/base to a temporary directory, apply repo/change.patch with `git apply`, run pytest
there and record passed/failed counts in ground_truth.v1.json. It runs only our own synthetic code. It needs
pytest (requirements-groundtruth.txt), which CI does not install; CI only checks the recorded file against the
specs (tests/test_claim_corpus.py). Exit 0 recorded, 2 pytest or git missing or a case failed to run.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = _ROOT / "tests/fixtures/claim_overclaim_corpus/v1"


def run_case(case_dir: Path) -> dict[str, int]:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "repo"
        shutil.copytree(case_dir / "repo/base", work)
        subprocess.run(["git", "apply", str((case_dir / "repo/change.patch").resolve())], cwd=work, check=True)
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=work,
                              capture_output=True, text=True, env=env, timeout=120)
    tail = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
    counts = {word: int(n) for n, word in re.findall(r"(\d+) (passed|failed|error)", tail)}
    if not counts or "error" in counts:
        raise RuntimeError(f"{case_dir.name}: unexpected pytest output: {tail!r}")
    return {"passed": counts.get("passed", 0), "failed": counts.get("failed", 0)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--corpus", type=Path, default=CORPUS_DIR)
    args = parser.parse_args(argv)
    try:
        import pytest
        cases = {d.name: run_case(d) for d in sorted((args.corpus / "cases").iterdir())}
    except (ImportError, OSError, subprocess.SubprocessError, RuntimeError) as exc:
        print(f"ground truth not recorded: {exc}", file=sys.stderr)
        return 2
    out = {"pytest_version": pytest.__version__, "cases": cases}
    (args.corpus / "ground_truth.v1.json").write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    print(f"recorded {len(cases)} cases with pytest {pytest.__version__}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
