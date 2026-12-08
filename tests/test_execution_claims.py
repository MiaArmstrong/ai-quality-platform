"""Mechanical guard against stale claims that real provider execution is disabled.

The three-tier evaluation tool defines `--run` and `--run-recovery`, which can
start real provider execution when every guard passes.  Documentation and the
module docstring must not claim otherwise.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "three_tier_evaluation.py"

# Phrases that were true of an earlier milestone and are false of current behavior.
# "currently offline-only" targets claims about the three-tier tool; reword this
# entry if a genuinely offline feature ever needs that phrase.
STALE_DOC_PHRASES = (
    "cannot start real provider execution",
    "real execution remains disabled",
    "real provider evaluation remains disabled",
    "no economy-tier role has completed a real-provider run",
    "no real economy-tier execution has been authorized or demonstrated",
    "currently offline-only",
)


def _read(path: Path) -> str:
    assert path.is_file(), f"missing expected file: {path}"
    text = path.read_text(encoding="utf-8")
    assert text.strip(), f"empty file: {path}"
    return text


def _cli_flags(source: str) -> set[str]:
    """Return every string literal passed to an `add_argument` call."""
    flags: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "add_argument":
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    flags.add(arg.value)
    return flags


def _stale_hits(text: str) -> list[str]:
    folded = " ".join(text.lower().split())
    return [phrase for phrase in STALE_DOC_PHRASES if phrase in folded]


class ExecutionClaimTests(unittest.TestCase):
    def test_tool_docstring_does_not_deny_run_flag(self) -> None:
        source = _read(TOOL)
        flags = _cli_flags(source)
        self.assertIn("--run", flags, "CLI must define --run for this guard to be meaningful")
        self.assertIn("--run-recovery", flags)
        docstring = ast.get_docstring(ast.parse(source))
        self.assertTrue(docstring, "tool module docstring is missing")
        self.assertIn("--run", docstring)
        self.assertEqual([], _stale_hits(docstring))

    def test_docs_do_not_claim_real_execution_is_disabled(self) -> None:
        docs = sorted((ROOT / "docs" / "wiki-staging").glob("*.md"))
        self.assertGreater(len(docs), 0, "no wiki-staging docs found")
        knowledge = sorted((ROOT / "knowledge" / "mempalace").glob("*.md"))
        self.assertGreater(len(knowledge), 0, "no working-memory docs found")
        files = [
            ROOT / "README.md",
            ROOT / "orchestration" / "README.md",
            *docs,
            *knowledge,
        ]
        for path in files:
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                self.assertEqual([], _stale_hits(_read(path)))

    def test_stale_phrase_detector_detects(self) -> None:
        self.assertEqual(
            ["real execution remains disabled"],
            _stale_hits("Real execution\nremains   disabled until later."),
        )
        self.assertEqual([], _stale_hits("Real execution requires guards."))


if __name__ == "__main__":
    unittest.main()
