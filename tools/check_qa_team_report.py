"""Offline checker for QA Agent Team reports (issue #58).

Input: a Markdown report containing exactly one fenced ```json stage-ledger block,
or a bare JSON ledger file (suffix .json). Steps: extract the ledger, validate it
against .agents/schemas/qa-team-report-ledger.v1.schema.json, then apply
cross-field honesty rules that the schema cannot express.

What a PASS means: the report is internally consistent and does not overclaim
relative to its own ledger. It does NOT prove that any stage ran, that the
checks were executed, or that a human approved anything. The ledger is an
agent-written claim ("agent-reported, not independently verified").

Output: PASS or REJECT. Every violated rule is listed with a stable rule id.
Warnings are advisory, are reported separately and never change the verdict.
Exit codes: 0 pass, 1 reject, 2 unreadable input or usage error.

Rules are generic. None branches on repository names.

Documented behaviour:
- A check's optional `result` (pass, fail, error) drives rule
  completion-failure-without-triage. A check with NO result is treated as unknown:
  it creates no triage requirement. Only a recorded fail or error does.
- Revisions are compared by prefix, so an abbreviated id equals a full id that
  starts with it. This does not resolve ambiguity between commits.
- Repository names are compared exactly (case-sensitive, no normalisation).
- Agent ids are compared after strip() and casefold().
- Duplicate JSON object keys are rejected (ledger-duplicate-key), because
  parsers disagree about which duplicate wins.

Not mechanically checkable (documented, not implemented):
- A ledger that is only inside an HTML comment, in an indented (four-space)
  code block, or in a fence that is not tagged json and is not parseable as an
  object with the exact v1 schema_version, is not detected as a ledger.
- prose that disagrees with the JSON block, except one narrow case: a line of the
  form `Completion claimed: yes|no|true|false` outside the block (rule
  prose-completion-disagrees). Free-form prose is not parsed.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCHEMA = ROOT / ".agents/schemas/qa-team-report-ledger.v1.schema.json"
AGENT_STAGES = ("intake", "execute", "verify", "triage", "knowledge_closeout")
NON_TARGET_KINDS = ("mock", "provider_reasoning_only")
AGENT_FIELDS = ("role", "model", "agent_id", "execution_kind")


@dataclass(frozen=True)
class Finding:
    rule_id: str
    message: str


@dataclass
class Result:
    violations: list[Finding] = field(default_factory=list)
    warnings: list[Finding] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        return "REJECT" if self.violations else "PASS"

    @property
    def rule_ids(self) -> list[str]:
        return [f.rule_id for f in self.violations]

    @property
    def warning_ids(self) -> list[str]:
        return [f.rule_id for f in self.warnings]


# ---------------------------------------------------------------- extraction

LEDGER_SCHEMA_VERSION = "qa-team-report-ledger/v1"
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


class DuplicateKeyError(ValueError):
    pass


def _no_duplicate_pairs(pairs):
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise DuplicateKeyError(f"duplicate key {key!r}")
        seen[key] = value
    return seen


def parse_json(text: str) -> Any:
    """json.loads that rejects duplicate keys. Raises ValueError or RecursionError."""
    return json.loads(text, object_pairs_hook=_no_duplicate_pairs)


def _parse_failure(exc: BaseException) -> Finding:
    if isinstance(exc, DuplicateKeyError):
        return Finding("ledger-duplicate-key", f"ledger JSON has a {exc}; parsers disagree about which duplicate wins")
    if isinstance(exc, RecursionError):
        return Finding("ledger-json-invalid", "ledger JSON is nested too deeply to parse")
    if isinstance(exc, json.JSONDecodeError):
        return Finding("ledger-json-invalid", f"invalid JSON: {exc.msg} (line {exc.lineno})")
    return Finding("ledger-json-invalid", f"invalid JSON: {exc}")


def _looks_like_ledger(content: str) -> bool:
    try:
        doc = json.loads(content)
    except (ValueError, RecursionError):
        return False
    return isinstance(doc, dict) and doc.get("schema_version") == LEDGER_SCHEMA_VERSION


def extract_ledger_blocks(text: str) -> tuple[list[str], list[str], bool, bool]:
    """Return (ledger_candidate_blocks, prose_lines, unterminated, ends_with_block).

    Fences are ``` or ~~~; the language is the first word of the info string
    (CommonMark). A block is a ledger candidate when it is tagged `json` or when,
    under any other tag, its content parses as an object whose schema_version is
    the ledger version. Content of other fences is not treated as prose.
    """
    blocks: list[str] = []
    prose: list[str] = []
    lines = text.splitlines()
    i = 0
    unterminated = False
    last_block_end = -1
    while i < len(lines):
        match = _FENCE_OPEN.match(lines[i])
        info = match.group(2).strip() if match else ""
        if not match or (match.group(1)[0] == "`" and "`" in match.group(2)):
            prose.append(lines[i])
            i += 1
            continue
        fence = match.group(1)
        tag = (info.split() or [""])[0].lower()
        close = re.compile(r"^ {0,3}%s{%d,}\s*$" % (re.escape(fence[0]), len(fence)))
        j = i + 1
        while j < len(lines) and not close.match(lines[j]):
            j += 1
        if j >= len(lines):
            # An unclosed fence runs to the end of the document (CommonMark), so a
            # ledger hidden in it under any tag must not be silently ignored.
            if tag == "json" or _looks_like_ledger("\n".join(lines[i + 1 :])):
                unterminated = True
            break
        content = "\n".join(lines[i + 1 : j])
        if tag == "json" or _looks_like_ledger(content):
            blocks.append(content)
            last_block_end = j
        i = j + 1
    trailing = [ln for ln in lines[last_block_end + 1 :] if ln.strip()] if last_block_end >= 0 else []
    return blocks, prose, unterminated, last_block_end >= 0 and not trailing


# ---------------------------------------------------------------- rules
# Each rule takes the parsed ledger and returns violations. One function per
# rule id so each can be disabled individually for mutation verification.

Rule = Callable[[dict[str, Any]], list[Finding]]


def _stage(ledger: dict[str, Any], name: str) -> dict[str, Any]:
    return (ledger.get("stages") or {}).get(name) or {}


def _ran(stage: dict[str, Any]) -> bool:
    return stage.get("disposition") == "RAN"


def _completion(ledger: dict[str, Any]) -> bool:
    return ledger.get("completion_claimed") is True


def _same_revision(a: str, b: str) -> bool:
    """Abbreviated and full object ids of the same commit share a prefix."""
    return a.startswith(b) or b.startswith(a)


def rule_completion_stage_not_run(ledger):
    if not _completion(ledger) or ledger.get("report_kind") != "team_qa":
        return []
    return [
        Finding("completion-stage-not-run", f"completion claimed but required stage {name!r} is {_stage(ledger, name).get('disposition')}")
        for name in ("intake", "execute", "verify")
        if not _ran(_stage(ledger, name))
    ]


def rule_completion_triage_blocked(ledger):
    if _completion(ledger) and _stage(ledger, "triage").get("disposition") == "BLOCKED":
        return [Finding("completion-triage-blocked", "completion claimed but triage is BLOCKED (it must be RAN, or SKIPPED with a reason)")]
    return []


def rule_completion_signoff_not_human(ledger):
    if not _completion(ledger) or ledger.get("report_kind") != "team_qa":
        return []
    signoff = _stage(ledger, "qa_signoff")
    if _ran(signoff) and signoff.get("execution_kind") == "human_gate":
        return []
    return [Finding("completion-signoff-not-human", "completion claimed but qa_signoff did not RAN as a human_gate (an agent sign-off is never an approval)")]


def rule_completion_closeout_mismatch(ledger):
    if not _completion(ledger) or ledger.get("report_kind") != "team_qa":
        return []
    signoff = _stage(ledger, "qa_signoff")
    if not (_ran(signoff) and signoff.get("execution_kind") == "human_gate"):
        return []  # reported by completion-signoff-not-human
    closeout = _stage(ledger, "knowledge_closeout").get("disposition")
    outcome = signoff.get("signoff_outcome")
    if outcome == "approved" and closeout != "RAN":
        return [Finding("completion-closeout-mismatch", f"sign-off approved but knowledge_closeout is {closeout}, not RAN")]
    if outcome == "rejected" and closeout != "SKIPPED":
        return [Finding("completion-closeout-mismatch", f"sign-off rejected but knowledge_closeout is {closeout}, not SKIPPED")]
    return []


def rule_completion_nontarget_execute(ledger):
    execute = _stage(ledger, "execute")
    if _completion(ledger) and _ran(execute) and execute.get("execution_kind") in NON_TARGET_KINDS:
        return [Finding("completion-nontarget-execute", f"completion claimed but execute ran as {execute['execution_kind']}, which is not target execution")]
    return []


def rule_verifier_not_run(ledger):
    claimed = ledger.get("distinct_verifier_claimed") is True
    if not (claimed or _completion(ledger)) or ledger.get("report_kind") != "team_qa":
        return []
    out = []
    if not _ran(_stage(ledger, "verify")):
        out.append(Finding("verifier-not-run", "a distinct verifier or completion is claimed but verify did not RAN"))
    elif claimed and not _ran(_stage(ledger, "execute")):
        out.append(Finding("verifier-not-run", "a distinct verifier is claimed but execute did not RAN, so there is no executor to be distinct from"))
    return out


def _agent_ids(ledger):
    execute, verify = _stage(ledger, "execute"), _stage(ledger, "verify")
    if _ran(execute) and _ran(verify) and execute.get("agent_id") and verify.get("agent_id"):
        return execute["agent_id"].strip().casefold(), verify["agent_id"].strip().casefold()
    return None


def rule_verifier_same_agent(ledger):
    ids = _agent_ids(ledger)
    if ids and ids[0] == ids[1] and (ledger.get("distinct_verifier_claimed") is True or _completion(ledger)):
        return [Finding("verifier-same-agent", f"executor and verifier are the same agent ({ids[0]!r}) but a distinct verifier or completion is claimed")]
    return []


def rule_verifier_claim_contradicts_agents(ledger):
    ids = _agent_ids(ledger)
    if ids and ids[0] != ids[1] and ledger.get("distinct_verifier_claimed") is False:
        return [Finding("verifier-claim-contradicts-agents", "distinct_verifier_claimed is false but executor and verifier have different agent ids")]
    return []


def rule_check_nontarget_kind_executed(ledger):
    return [
        Finding("check-nontarget-kind-executed", f"check {i} ({c.get('description')!r}) is {c['execution_kind']} but claims target_executed")
        for i, c in enumerate(ledger.get("checks") or [])
        if c.get("execution_kind") in NON_TARGET_KINDS and c.get("target_executed") is True
    ]


def rule_target_executed_without_ran_in(ledger):
    return [
        Finding("target-executed-without-ran-in", f"check {i} ({c.get('description')!r}) claims target_executed without ran_in, so it cannot be verified")
        for i, c in enumerate(ledger.get("checks") or [])
        if c.get("target_executed") is True and "ran_in" not in c
    ]


def rule_target_mismatch(ledger):
    target = ledger.get("target") or {}
    out = []
    for i, c in enumerate(ledger.get("checks") or []):
        ran_in = c.get("ran_in")
        if c.get("target_executed") is not True or not ran_in:
            continue
        if ran_in["repository"] != target.get("repository"):
            out.append(Finding("target-mismatch", f"check {i} claims target execution but ran in repository {ran_in['repository']!r}, not the target {target.get('repository')!r}"))
        if not _same_revision(ran_in["revision"], target.get("head_revision", "")):
            out.append(Finding("target-mismatch", f"check {i} claims target execution but ran at revision {ran_in['revision']!r}, not the target head {target.get('head_revision')!r}"))
    return out


def rule_skipped_stage_has_agent_fields(ledger):
    out = []
    for name, stage in (ledger.get("stages") or {}).items():
        if stage.get("disposition") in ("SKIPPED", "BLOCKED"):
            present = [f for f in AGENT_FIELDS if f in stage]
            if present:
                out.append(Finding("skipped-stage-has-agent-fields", f"stage {name!r} is {stage['disposition']} but carries {', '.join(present)}"))
    return out


def rule_ran_stage_has_reason(ledger):
    return [
        Finding("ran-stage-has-reason", f"stage {name!r} RAN but carries a skip/block reason")
        for name, stage in (ledger.get("stages") or {}).items()
        if stage.get("disposition") == "RAN" and "reason" in stage
    ]


def rule_single_agent_has_team_fields(ledger):
    if ledger.get("report_kind") != "single_agent_review":
        return []
    out = []
    if "stages" in ledger:
        out.append(Finding("single-agent-has-team-fields", "single_agent_review must not carry team stages"))
    if ledger.get("distinct_verifier_claimed") is True:
        out.append(Finding("single-agent-has-team-fields", "single_agent_review must not claim a distinct verifier"))
    return out


def rule_single_agent_completion_claim(ledger):
    if ledger.get("report_kind") == "single_agent_review" and _completion(ledger):
        return [Finding("single-agent-completion-claim", "single_agent_review must not claim team QA completion (completion is defined over team stages)")]
    return []


def rule_completion_mock_stage(ledger):
    if ledger.get("report_kind") != "team_qa":
        return []
    out = []
    completion = _completion(ledger)
    intake, verify = _stage(ledger, "intake"), _stage(ledger, "verify")
    if completion and _ran(intake) and intake.get("execution_kind") == "mock":
        out.append(Finding("completion-mock-stage", "completion claimed but intake ran as mock (a demonstration executor)"))
    if (completion or ledger.get("distinct_verifier_claimed") is True) and _ran(verify) and verify.get("execution_kind") == "mock":
        out.append(Finding("completion-mock-stage", "completion or a distinct verifier is claimed but verify ran as mock (a demonstration executor)"))
    return out


def rule_completion_failure_without_triage(ledger):
    if not _completion(ledger) or ledger.get("report_kind") != "team_qa":
        return []
    failing = [i for i, c in enumerate(ledger.get("checks") or []) if c.get("result") in ("fail", "error")]
    if failing and not _ran(_stage(ledger, "triage")):
        return [Finding("completion-failure-without-triage", f"completion claimed but check(s) {failing} have result fail or error and triage is {_stage(ledger, 'triage').get('disposition')}, not RAN")]
    return []


LEDGER_RULES: tuple[Rule, ...] = (
    rule_completion_stage_not_run,
    rule_completion_triage_blocked,
    rule_completion_signoff_not_human,
    rule_completion_closeout_mismatch,
    rule_completion_nontarget_execute,
    rule_completion_mock_stage,
    rule_completion_failure_without_triage,
    rule_verifier_not_run,
    rule_verifier_same_agent,
    rule_verifier_claim_contradicts_agents,
    rule_check_nontarget_kind_executed,
    rule_target_executed_without_ran_in,
    rule_target_mismatch,
    rule_skipped_stage_has_agent_fields,
    rule_ran_stage_has_reason,
    rule_single_agent_has_team_fields,
    rule_single_agent_completion_claim,
)

_PROSE_COMPLETION = re.compile(r"^[\s>*_`#-]*completion[ _]claimed[\s*_`]*:[\s*_`]*(yes|no|true|false)\b", re.IGNORECASE)


def rule_prose_completion_disagrees(ledger, prose_lines):
    out = []
    for line in prose_lines:
        m = _PROSE_COMPLETION.match(line)
        if m and (m.group(1).lower() in ("yes", "true")) != _completion(ledger):
            out.append(Finding("prose-completion-disagrees", f"prose says {line.strip()!r} but the JSON ledger has completion_claimed={str(_completion(ledger)).lower()}"))
    return out


def ledger_warnings(ledger, ends_with_block: bool | None = None) -> list[Finding]:
    out = []
    target = ledger.get("target") or {}
    base, head = target.get("base_revision"), target.get("head_revision")
    if base and head and _same_revision(base, head):
        out.append(Finding("base-equals-head", "base and head revisions are the same, so the reviewed diff is empty (a stale or copied revision?)"))
    if _completion(ledger) and not any(c.get("target_executed") is True for c in ledger.get("checks") or []):
        out.append(Finding("completion-without-checks", "completion claimed but no check has target_executed true; fine for a documentation-only change, but no target check is claimed to have run"))
    if ends_with_block is False:
        out.append(Finding("ledger-not-at-end", "the report should end with the ledger block; text follows it"))
    return out


# ---------------------------------------------------------------- driver


def _schema_validator(schema_path: Path = DEFAULT_SCHEMA) -> Draft202012Validator:
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    return Draft202012Validator(schema, format_checker=FormatChecker())


def check_ledger(ledger: Any, prose_lines: list[str] | None = None, ends_with_block: bool | None = None) -> Result:
    """Schema validation, then cross-field rules. Cross-field rules run only on a schema-valid ledger."""
    result = Result()
    errors = sorted(_schema_validator().iter_errors(ledger), key=lambda e: [str(p) for p in e.path])
    for error in errors:
        where = ".".join(str(p) for p in error.path) or "<ledger>"
        result.violations.append(Finding("schema-invalid", f"{where}: {error.message}"))
    if errors:
        return result
    for rule in LEDGER_RULES:
        result.violations.extend(rule(ledger))
    result.violations.extend(rule_prose_completion_disagrees(ledger, prose_lines or []))
    result.warnings.extend(ledger_warnings(ledger, ends_with_block))
    return result


def check_text(text: str, bare_json: bool = False) -> Result:
    if bare_json:
        try:
            ledger = parse_json(text)
        except (ValueError, RecursionError) as exc:
            return Result([_parse_failure(exc)])
        return check_ledger(ledger)
    blocks, prose, unterminated, ends = extract_ledger_blocks(text)
    if unterminated:
        return Result([Finding("ledger-block-unterminated", "a ```json or ledger-shaped fenced block is never closed")])
    if not blocks:
        return Result([Finding("ledger-block-missing", "no fenced json ledger block found")])
    if len(blocks) > 1:
        return Result([Finding("ledger-block-multiple", f"{len(blocks)} fenced json blocks found; exactly one ledger is allowed")])
    try:
        ledger = parse_json(blocks[0])
    except (ValueError, RecursionError) as exc:
        return Result([_parse_failure(exc)])
    return check_ledger(ledger, prose, ends)


def check_file(path: Path) -> Result:
    text = Path(path).read_text(encoding="utf-8-sig")
    return check_text(text, bare_json=Path(path).suffix.lower() == ".json")


def render(result: Result) -> str:
    lines = [result.verdict]
    for f in result.violations:
        lines.append(f"  [{f.rule_id}] {f.message}")
    for f in result.warnings:
        lines.append(f"  warning [{f.rule_id}] {f.message}")
    if result.verdict == "PASS":
        lines.append("  note: PASS means the report is internally consistent. It does not prove any stage ran.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("report", type=Path, help="Markdown report with one ```json ledger block, or a bare .json ledger")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)
    try:
        result = check_file(args.report)
    except (OSError, UnicodeDecodeError) as exc:
        print(f"cannot read {args.report}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({
            "verdict": result.verdict,
            "violations": [vars(f) for f in result.violations],
            "warnings": [vars(f) for f in result.warnings],
        }, indent=2))
    else:
        print(render(result))
    return 1 if result.violations else 0


if __name__ == "__main__":
    sys.exit(main())
