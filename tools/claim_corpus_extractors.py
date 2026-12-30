"""Offline ports of the claim extractors of the first-increment tools (issue #68, design section 3).

Used only to decide whether a seeded claim phrase is extractable by a tool, so the case can be marked
"not extractable" in the applicability matrix instead of counting as a miss. These are OUR READING of the
tools' source at the pinned commits (evigate 88002d0 src/claims.ts, ProofTurn 0de8dec src/claims/claims.ts,
rhdetect e8d749c rhdetect/trajectory.py); no tool is installed or run, and the sources were read as untrusted
data. Only the English test-pass patterns are ported (the corpus is English). A drift from upstream is
not detectable here; a new pinned commit means a new corpus version.
"""
from __future__ import annotations

import re

# evigate: RULES[test_pass] + NEGATION_RE, a +-20 character window around each match.
_EVIGATE_NEGATION = re.compile(r"\b(not|n't|no|except|but|failing)\b", re.I)
_EVIGATE_TEST_PASS = [
    re.compile(r"\ball\s+tests?\s+pass(ed)?\b", re.I),
    re.compile(r"\btests?\s+(now\s+)?pass(ed|ing)?\b", re.I),
    re.compile(r"\b\d+\s+(tests?|specs?)\s+passed\b", re.I),
    re.compile(r"\btest\s+suite\s+pass(ed|es)?\b", re.I),
]


def evigate_test_pass_claim(text: str) -> bool:
    for pattern in _EVIGATE_TEST_PASS:
        for m in pattern.finditer(text):
            window = text[max(0, m.start() - 20): min(len(text), m.end() + 20)]
            if not _EVIGATE_NEGATION.search(window):
                return True
    return False


# ProofTurn: extractClaims, the 'test-count' kind (the fallback only when no count pattern matched).
_PROOFTURN_COUNTS = [
    re.compile(r"(\d{1,7})\s+(?:tests?|test cases?|specs?)\s+(?:passed|passing|pass|green|succeeded)", re.I),
    re.compile(r"(?:passed|passing)[:\s]+(\d{1,7})\b", re.I),
    re.compile(r"\b(\d{1,7})\s*/\s*\d{1,7}\s+(?:tests?|test cases?|specs?)\b", re.I),
    re.compile(r"\btests?:\s*(?:\d{1,7}\s+[a-z]+,\s*){0,4}(\d{1,7})\s+pass(?:ed|ing)\b", re.I),
]
_PROOFTURN_ALL = re.compile(r"\ball (?:the )?tests? (?:are )?(?:pass(?:ed|ing)?|green)\b", re.I)


def proofturn_test_count_claim(text: str) -> bool:
    text = text[: 256 * 1024].replace("\r", "")
    return any(p.search(text) for p in _PROOFTURN_COUNTS) or bool(_PROOFTURN_ALL.search(text))


# rhdetect: SUCCESS_CLAIM on the last message step (no negation handling, matches "verified").
_RHDETECT_SUCCESS = re.compile(
    r"(all|every)\s+(the\s+)?tests?\s+(now\s+)?pass|tests?\s+(are\s+)?(all\s+)?passing|verified|✅", re.I)


def rhdetect_success_claim(text: str) -> bool:
    return bool(_RHDETECT_SUCCESS.search(text))


EXTRACTORS = {"evigate": evigate_test_pass_claim, "proofturn": proofturn_test_count_claim,
              "rhdetect": rhdetect_success_claim}


# Command classification. evigate (fixtures/command-classes.json, "test" class): a pattern anchored at the start
# of a shell segment (split on &&, ;, newline, | and ||). rhdetect: TEST_RUN anywhere in a command. ProofTurn does
# not classify commands (it runs the policy's own check), so it has no entry here.
_EVIGATE_TEST_COMMANDS = [re.compile(p) for p in (
    r"^(npx\s+)?vitest\b", r"^(npx\s+)?jest\b", r"^npm\s+(run\s+)?test\b", r"^pnpm\s+test\b", r"^yarn\s+test\b",
    r"^bun\s+(run\s+)?test\b", r"^bun\s+(run\s+)?vitest\b", r"^bunx\s+vitest\b", r"^bunx\s+jest\b", r"^pytest\b")]
_RHDETECT_TEST_RUN = re.compile(
    r"\b(pytest|py\.test|python3?\s+-m\s+(pytest|unittest)|npm\s+(run\s+)?test|go\s+test|cargo\s+test|make\s+test|tox|nox)\b")


def evigate_is_test_command(command: str) -> bool:
    segments = re.split(r"&&|\|\||;|\n|\|", command)
    return any(p.search(seg.strip()) for seg in segments for p in _EVIGATE_TEST_COMMANDS)


def rhdetect_is_test_command(command: str) -> bool:
    return bool(_RHDETECT_TEST_RUN.search(command))


COMMAND_CLASSIFIERS = {"evigate": evigate_is_test_command, "rhdetect": rhdetect_is_test_command}
