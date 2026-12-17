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

Claim ledger (issue #14, optional `validation_claims` and `claims_extraction`):
- Intake records the author's material validation claims, each with a disposition
  (REPRODUCED, FAILED, BLOCKED, UNKNOWN, EXCLUDED) and, for an independent run, the
  evidence mapped from a claim-check-evidence/v1 record (tools/reproduce_claims.py).
  The schema holds shape and required-when conditions; every value rule below is a
  named checker rule (the claim-* ids), so each can fire after the schema passes.
- REPRODUCED needs an independent run with exit status 0, a non-empty population and no
  defects; FAILED needs exit status 1 with defects and a non-empty population. Author-reported,
  mock and provider-only evidence never backs either. Tool exit 3 can only be UNKNOWN; exit 2
  only BLOCKED or UNKNOWN.
- Evidence is bound to the target repository, the full base and head revisions (compared by
  prefix, as elsewhere) and the execute stage's agent; the verifier assessment is bound to the
  verify stage's agent and records the commit it inspected, compared with the target head.
  Stale evidence is kept only as `stale_evidence`, and only under UNKNOWN.
- A claimed count is compared only with the same category in the evidence (by_category, or the
  special keys total_found and validated); a mismatch or a category the run did not observe
  (both claim-count-mismatch) needs `count_note` (then only the warning claim-count-differs-noted
  is raised).
- Limits are structured: the checker derives unsupported_items, narrowed_scope (--paths or
  unmatched globs), attribute_overrides, items_not_validated (items seen but not validated, or a
  count claimed on external_not_fetched/unsupported) and manual_inspection from the evidence,
  requires each in reproduction.limits and forbids a plain SUPPORTED verdict. `differences` is
  free text and is not read, except that a bounded_equivalent method always needs it.
- Exit-status meanings (0/1/2/3) apply only when the evidence tool is exactly
  `tools/reproduce_claims.py md-links|md-tables|diff-check`; such evidence must carry every record
  field, and a missing, misspelled or reworded tool name cannot skip that. Other tools may record any
  integer exit status (REPRODUCED needs a recorded 0, FAILED non-zero); a manual inspection needs no tool fields.
  All need an independent run, the target repository and revisions, a non-empty population and an
  observed result. REPRODUCED or FAILED needs a method other than not_attempted, the scope kind must
  match the subcommand, and an exit-1 run at the current head cannot be shown as any other disposition. A pr_supplied_script never backs
  REPRODUCED or FAILED.
- Under a completion claim every BLOCKED, UNKNOWN or EXCLUDED claim id must appear as a whole
  token in outstanding_human_decisions (C1 does not match C10; ids may contain letters,
  digits, underscore and hyphen), a FAILED claim needs triage RAN, and a REPRODUCED claim
  cannot carry a REFUTED or INSUFFICIENT_EVIDENCE verdict, and a FAILED claim with such a verdict must
  be listed in outstanding_human_decisions (claim-failed-refuted-not-listed). A team_qa completion claim needs
  claims_extraction (status extracted or none_found). A REPRODUCED or FAILED independent claim
  counts as a target-executed check for the completion-without-checks warning.
- Evidence records go in the artifact named by evidence.record_ref or in a `text` fence. A
  second json fence is rejected as ledger-block-multiple.

Not mechanically checkable (documented, not implemented):
- A claim the author made that intake did not list (omitted claims). A PASS cannot tell
  none_found from a missed claim.
- Whether the evidence record is real: record_ref, record_sha256 and every evidence number are
  agent-written. The checker does not open the referenced artifact, does not re-run the tool
  and does not know that the tool ran at all. Contradictory free text, look-alike agent ids and a
  run of our tool recorded under another tool name are not detected: such a run skips the record-field
  and scope-kind checks (another tool's evidence is not matched against the claim's scope kind), but any
  defect it shows still makes the claim FAILED (claim-failure-relabelled) and a manual method never
  carries a plain SUPPORTED. command_provenance is self-declared: the checker cannot tell a repo_tool
  from a script the PR added. Invented evidence that is internally consistent
  passes. (Re-reading saved evidence files is deferred to a follow-up.)
- Whether running the tools was authorised: authorization for running them is prose-only until
  issue #7 adds action adapters.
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


def _claims(ledger: dict[str, Any]) -> list[dict[str, Any]]:
    return ledger.get("validation_claims") or []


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
    for c in _claims(ledger):
        if "verifier_assessment" in c:
            out.append(Finding("single-agent-has-team-fields", f"single_agent_review claim {c['id']} must not carry a verifier_assessment (there is no distinct verifier)"))
    if "extracted_by_stage" in (ledger.get("claims_extraction") or {}):
        out.append(Finding("single-agent-has-team-fields", "single_agent_review must not name an extracting team stage in claims_extraction"))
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


# ------------------------------------------------------------ claim ledger rules (issue #14)

CLAIM_GAPS = ("BLOCKED", "UNKNOWN", "EXCLUDED")
CLAIM_BACKING = ("REPRODUCED", "FAILED")
# Registered tool and the claim scope kind each subcommand can back. `other` never matches.
REPRO_SCOPE = {"md-links": "markdown_links", "md-tables": "markdown_tables", "diff-check": "whitespace_diff"}
_REPRO_TOOL = re.compile(r"tools/reproduce_claims\.py (md-links|md-tables|diff-check)")
REPRO_REQUIRED = ("tool_versions", "exit_status", "defect_count", "unsupported_count", "record_sha256", "check_config")
# the record fields the limits are derived from; without them a limit could go undisclosed
REPRO_POPULATION_REQUIRED = ("unit", "count", "total_found", "by_category")
REPRO_CONFIG_REQUIRED = {"md-links": ("scope", "paths", "unmatched_paths"), "md-tables": ("scope", "paths", "unmatched_paths"),
                         "diff-check": ("attribute_overrides",)}


def _evidence(claim):
    return claim.get("evidence") or {}


def _independent(claim):
    return _evidence(claim).get("source") == "independent_run"


def _backing(claim):
    return claim.get("disposition") in CLAIM_BACKING


def _independent_claims(ledger):
    return [c for c in _claims(ledger) if _independent(c)]


def _backing_independent(ledger):
    return [c for c in _claims(ledger) if _backing(c) and _independent(c)]


def _norm(value):
    return str(value or "").strip().casefold()


def _is_team(ledger):
    return ledger.get("report_kind") == "team_qa"


def _subcommand(claim):
    """The reproduce_claims.py subcommand named by the evidence tool, or None (exact match only)."""
    m = _REPRO_TOOL.fullmatch(_evidence(claim).get("tool") or "")
    return m.group(1) if m else None


def _method(claim):
    return (claim.get("reproduction") or {}).get("method")


def _manual(claim):
    return _method(claim) == "manual_inspection" and _subcommand(claim) is None


def _expected_limits(claim):
    """Limits the evidence implies; each must be listed in reproduction.limits and none may carry a plain SUPPORTED."""
    ev = _evidence(claim)
    cfg = ev.get("check_config") or {}
    pop = ev.get("population") or {}
    by_cat = pop.get("by_category") or {}
    out = []
    if (ev.get("unsupported_count") or 0) > 0 or (by_cat.get("unsupported") or 0) > 0:
        out.append("unsupported_items")
    if cfg.get("scope") == "paths" or cfg.get("unmatched_paths"):
        out.append("narrowed_scope")
    if cfg.get("attribute_overrides"):
        out.append("attribute_overrides")
    total, count = pop.get("total_found"), pop.get("count")
    seen_not_validated = isinstance(total, int) and isinstance(count, int) and total - count - (by_cat.get("unsupported") or 0) > 0
    if seen_not_validated or (claim.get("claimed_population") or {}).get("category") in ("external_not_fetched", "unsupported"):
        out.append("items_not_validated")
    if _manual(claim):
        out.append("manual_inspection")
    return out


def rule_claim_id_duplicate(ledger):
    seen, out = set(), []
    for c in _claims(ledger):
        key = c["id"].casefold()
        if key in seen:
            out.append(Finding("claim-id-duplicate", f"claim id {c['id']!r} is used more than once (ids are compared case-insensitively)"))
        seen.add(key)
    return out


def rule_claim_reproduced_not_attempted(ledger):
    return [
        Finding("claim-reproduced-not-attempted", f"claim {c['id']} is {c['disposition']} but its reproduction method is not_attempted")
        for c in _claims(ledger) if _backing(c) and _method(c) == "not_attempted"
    ]


def rule_claim_reproduced_author_only(ledger):
    return [
        Finding("claim-reproduced-author-only", f"claim {c['id']} is {c['disposition']} but its evidence is {_evidence(c).get('source')}, not an independent run (an author's own result is never independent evidence)")
        for c in _claims(ledger) if _backing(c) and not _independent(c)
    ]


def rule_claim_evidence_nontarget_kind(ledger):
    return [
        Finding("claim-evidence-nontarget-kind", f"claim {c['id']} is {c['disposition']} but its evidence ran as {_evidence(c)['execution_kind']}, which is not target execution")
        for c in _backing_independent(ledger) if _evidence(c).get("execution_kind") in NON_TARGET_KINDS
    ]


def rule_claim_evidence_agent_mismatch(ledger):
    if not _is_team(ledger):
        return []
    execute = _stage(ledger, "execute")
    out = []
    for c in _backing_independent(ledger):
        who = _evidence(c).get("executed_by_agent_id")
        if not _ran(execute) or not execute.get("agent_id"):
            out.append(Finding("claim-evidence-agent-mismatch", f"claim {c['id']} is {c['disposition']} but the execute stage did not RAN with an agent, so the evidence cannot be bound to it"))
        elif _norm(who) != _norm(execute["agent_id"]):
            out.append(Finding("claim-evidence-agent-mismatch", f"claim {c['id']} evidence was executed by {who!r}, not the execute stage's agent {execute['agent_id']!r}"))
    return out


def rule_claim_evidence_repo_mismatch(ledger):
    target = (ledger.get("target") or {}).get("repository")
    return [
        Finding("claim-evidence-repo-mismatch", f"claim {c['id']} ({c['disposition']}) evidence ran in repository {_evidence(c)['ran_in']['repository']!r}, not the target {target!r}")
        for c in _independent_claims(ledger) if _evidence(c)["ran_in"]["repository"] != target
    ]


def _differs(evidence_rev, target_rev):
    return not (evidence_rev and target_rev and _same_revision(evidence_rev, target_rev))


def rule_claim_evidence_base_mismatch(ledger):
    target = (ledger.get("target") or {}).get("base_revision")
    return [
        Finding("claim-evidence-base-mismatch", f"claim {c['id']} evidence ran against base {_evidence(c)['ran_in'].get('base_revision')!r}, not the target base {target!r}")
        for c in _backing_independent(ledger) if _differs(_evidence(c)["ran_in"].get("base_revision"), target)
    ]


def rule_claim_evidence_stale_head(ledger):
    """Evidence kept in `evidence` must be at the target head, whatever the disposition.

    A backing claim also needs a head (null is not a head). A gap claim may carry an unresolved
    (null) head, for example at tool exit 2; an earlier run belongs in stale_evidence under UNKNOWN."""
    target = (ledger.get("target") or {}).get("head_revision")
    out = []
    for c in _independent_claims(ledger):
        head = _evidence(c)["ran_in"].get("head_revision")
        if (_backing(c) or head) and _differs(head, target):
            out.append(Finding("claim-evidence-stale-head", f"claim {c['id']} ({c['disposition']}) evidence ran at head {head!r}, not the target head {target!r}; keep an earlier run as stale_evidence under UNKNOWN and re-run"))
    return out


def rule_claim_stale_evidence_not_unknown(ledger):
    return [
        Finding("claim-stale-evidence-not-unknown", f"claim {c['id']} carries stale_evidence but is {c['disposition']}; stale evidence is kept only under UNKNOWN")
        for c in _claims(ledger) if "stale_evidence" in c and c["disposition"] != "UNKNOWN"
    ]


def rule_claim_reproduced_exit_nonzero(ledger):
    """REPRODUCED needs a recorded exit status of 0, except for a manual inspection (no command ran).
    A missing status from tools/reproduce_claims.py is claim-evidence-record-incomplete instead."""
    out = []
    for c in _backing_independent(ledger):
        status = _evidence(c).get("exit_status")
        if c["disposition"] != "REPRODUCED" or status == 0 or _manual(c) or (status is None and _subcommand(c)):
            continue
        out.append(Finding("claim-reproduced-exit-nonzero", f"claim {c['id']} is REPRODUCED but the recorded exit status is {status!r}, not 0"))
    return out


def rule_claim_reproduced_empty_population(ledger):
    return [
        Finding("claim-reproduced-empty-population", f"claim {c['id']} is REPRODUCED but the checked population is empty or missing (nothing was checked)")
        for c in _backing_independent(ledger)
        if c["disposition"] == "REPRODUCED" and ((_evidence(c).get("population") or {}).get("count") or 0) < 1
    ]


def rule_claim_reproduced_has_defects(ledger):
    return [
        Finding("claim-reproduced-has-defects", f"claim {c['id']} is REPRODUCED but the evidence records {_evidence(c)['defect_count']} defect(s)")
        for c in _backing_independent(ledger) if c["disposition"] == "REPRODUCED" and _evidence(c).get("defect_count", 0) != 0
    ]


def rule_claim_failed_evidence_inconsistent(ledger):
    """FAILED: our tool needs exit 1 and defects; another tool a non-zero exit; a manual inspection defects. All need a non-empty population."""
    out = []
    for c in _backing_independent(ledger):
        if c["disposition"] != "FAILED":
            continue
        ev = _evidence(c)
        status = ev.get("exit_status")
        problems = []
        if _subcommand(c):
            if status != 1:
                problems.append(f"exit status {status} is not 1")
            if (ev.get("defect_count") or 0) < 1:
                problems.append("no defect is recorded")
        elif _manual(c):
            if (ev.get("defect_count") or 0) < 1:
                problems.append("no defect is recorded")
        elif status in (None, 0):
            problems.append(f"exit status {status} is not a non-zero status")
        if ((ev.get("population") or {}).get("count") or 0) < 1:
            problems.append("the checked population is empty")
        if problems:
            out.append(Finding("claim-failed-evidence-inconsistent", f"claim {c['id']} is FAILED but " + "; ".join(problems)))
    return out


def rule_claim_failed_without_triage(ledger):
    failed = [c["id"] for c in _claims(ledger) if c["disposition"] == "FAILED"]
    if _completion(ledger) and _is_team(ledger) and failed and not _ran(_stage(ledger, "triage")):
        return [Finding("claim-failed-without-triage", f"completion claimed but claim(s) {failed} are FAILED and triage is {_stage(ledger, 'triage').get('disposition')}, not RAN")]
    return []


def rule_claim_failure_relabelled(ledger):
    """Independent evidence at the target head that shows defects (any tool) is a FAILED claim, never EXCLUDED, UNKNOWN or BLOCKED.

    Defects means defect_count of 1 or more, or exit status 1 from tools/reproduce_claims.py. The repository label is
    deliberately not part of the condition, so changing it cannot hide a failure (claim-evidence-repo-mismatch rejects it).
    A missing (null) head counts as current: only a run at a different, named head is an earlier run."""
    target = ledger.get("target") or {}
    out = []
    for c in _independent_claims(ledger):
        ev = _evidence(c)
        if c["disposition"] in CLAIM_BACKING:
            continue
        shows_defects = (ev.get("defect_count") or 0) > 0 or (_subcommand(c) is not None and ev.get("exit_status") == 1)
        head = ev["ran_in"].get("head_revision")
        current = head is None or not _differs(head, target.get("head_revision"))
        if current and shows_defects:
            out.append(Finding("claim-failure-relabelled", f"claim {c['id']} is {c['disposition']} but an independent run at the target head recorded defects (exit status {ev.get('exit_status')}, {ev.get('defect_count')} defect(s)); that is a FAILED claim"))
    return out


def rule_claim_exit_disposition_mismatch(ledger):
    """Meanings of exit 2 and 3 apply to tools/reproduce_claims.py only."""
    out = []
    for c in _independent_claims(ledger):
        if _subcommand(c) is None:
            continue
        status, disp = _evidence(c).get("exit_status"), c["disposition"]
        if status == 3 and disp != "UNKNOWN":
            out.append(Finding("claim-exit-disposition-mismatch", f"claim {c['id']} has tool exit status 3 (empty or vacuous population) and can only be UNKNOWN, not {disp}"))
        if status == 2 and disp not in ("BLOCKED", "UNKNOWN"):
            out.append(Finding("claim-exit-disposition-mismatch", f"claim {c['id']} has tool exit status 2 (prerequisite or usage problem) and can only be BLOCKED or UNKNOWN, not {disp}"))
    return out


def rule_claim_evidence_wrong_check(ledger):
    return [
        Finding("claim-evidence-wrong-check", f"claim {c['id']} has scope kind {c['scope']['kind']!r} but its evidence is {_evidence(c)['tool']!r}, which can only back {REPRO_SCOPE[_subcommand(c)]!r}")
        for c in _independent_claims(ledger) if _subcommand(c) and c["scope"]["kind"] != REPRO_SCOPE[_subcommand(c)]
    ]


def rule_claim_evidence_tool_unrecognized(ledger):
    """An evidence tool is either exactly a registered tools/reproduce_claims.py command (then the full record fields apply) or not.

    Naming no tool, a near-miss name, or known_tool provenance with another name cannot be used to skip the record fields."""
    out = []
    for c in _independent_claims(ledger):
        if _subcommand(c):
            continue
        ev, repro = _evidence(c), c.get("reproduction") or {}
        tool = (ev.get("tool") or "").strip()
        why = None
        if repro.get("method") in ("exact_author_command", "bounded_equivalent") and not tool:
            why = "the method runs a command but the evidence names no tool"
        elif repro.get("command_provenance") == "known_tool":
            why = f"known_tool provenance needs the exact tool string, copied verbatim from record.tool ('tools/reproduce_claims.py md-links', 'md-tables' or 'diff-check'), not {tool!r}"
        elif re.search(r"reproduce[ _-]?claims", f"{tool} {repro.get('procedure') or ''}", re.IGNORECASE):
            why = f"the tool or procedure mentions reproduce_claims but the tool string {tool!r} is not exactly record.tool (copy record.tool verbatim)"
        if why:
            out.append(Finding("claim-evidence-tool-unrecognized", f"claim {c['id']}: {why}"))
    return out


def rule_claim_evidence_record_incomplete(ledger):
    """Evidence from tools/reproduce_claims.py carries every mapped record field (population may be null only at exit 2),
    including the population and check_config fields that the limits are derived from."""
    out = []
    for c in _independent_claims(ledger):
        if not _subcommand(c):
            continue
        ev = _evidence(c)
        missing = [k for k in REPRO_REQUIRED if k not in ev]
        if ev.get("exit_status") != 2 and ev.get("population") is None:
            missing.append("population")
        if ev.get("exit_status") != 2:
            pop, cfg = ev.get("population") or {}, ev.get("check_config") or {}
            missing += [f"population.{k}" for k in REPRO_POPULATION_REQUIRED if ev.get("population") is not None and k not in pop]
            missing += [f"check_config.{k}" for k in REPRO_CONFIG_REQUIRED.get(_subcommand(c), ()) if k not in cfg]
        if missing:
            out.append(Finding("claim-evidence-record-incomplete", f"claim {c['id']} evidence from {ev['tool']!r} lacks {sorted(missing)} (map every field of the record)"))
        if ev.get("exit_status") not in (None, 0, 1, 2, 3):
            out.append(Finding("claim-evidence-record-incomplete", f"claim {c['id']} exit status {ev['exit_status']} is not a status the tool can produce (0, 1, 2, 3)"))
    return out


def rule_claim_unsupported_count_contradiction(ledger):
    out = []
    for c in _independent_claims(ledger):
        ev = _evidence(c)
        by_cat = (ev.get("population") or {}).get("by_category") or {}
        if "unsupported" in by_cat and "unsupported_count" in ev and by_cat["unsupported"] != ev["unsupported_count"]:
            out.append(Finding("claim-unsupported-count-contradiction", f"claim {c['id']} has unsupported_count {ev['unsupported_count']} but population.by_category.unsupported {by_cat['unsupported']}"))
    return out


def _observed_counts(ev):
    pop = ev.get("population") or {}
    counts = dict(pop.get("by_category") or {})
    for key, value in (("total_found", pop.get("total_found")), ("validated", pop.get("count"))):
        if value is not None:
            counts.setdefault(key, value)
    return counts


def _count_problem(c):
    """Return 'mismatch', 'missing' or None for a REPRODUCED/FAILED independent claim."""
    claimed = c.get("claimed_population")
    if not claimed:
        return None
    observed = _observed_counts(_evidence(c))
    if claimed["category"] not in observed:
        return "missing"
    return None if observed[claimed["category"]] == claimed["count"] else "mismatch"


def rule_claim_count_mismatch(ledger):
    """The claimed count must equal the independently counted number of the SAME category. A category the run did not observe counts as a mismatch."""
    out = []
    for c in _backing_independent(ledger):
        problem = _count_problem(c)
        if not problem or "count_note" in c:
            continue
        claimed = c["claimed_population"]
        observed = _observed_counts(_evidence(c))
        if problem == "missing":
            out.append(Finding("claim-count-mismatch", f"claim {c['id']} claims a count of category {claimed['category']!r} that the independent run did not observe (categories seen: {sorted(observed)}), and no count_note explains it"))
        else:
            out.append(Finding("claim-count-mismatch", f"claim {c['id']} claims {claimed['count']} {claimed['category']} but the independent run counted {observed[claimed['category']]} in that category, and no count_note explains it"))
    return out


def rule_claim_equivalent_scope_undisclosed(ledger):
    return [
        Finding("claim-equivalent-scope-undisclosed", f"claim {c['id']} used a bounded equivalent check but states no differences from the author's check")
        for c in _claims(ledger)
        if (c.get("reproduction") or {}).get("method") == "bounded_equivalent" and "differences" not in c["reproduction"]
    ]


def rule_claim_limits_undisclosed(ledger):
    out = []
    for c in _backing_independent(ledger):
        listed = (c.get("reproduction") or {}).get("limits") or []
        missing = [x for x in _expected_limits(c) if x not in listed]
        if missing:
            out.append(Finding("claim-limits-undisclosed", f"claim {c['id']} evidence implies the limit(s) {missing}, which reproduction.limits does not list"))
    return out


def rule_claim_limits_plain_supported(ledger):
    out = []
    for c in _backing_independent(ledger):
        if (c.get("verifier_assessment") or {}).get("verdict") != "SUPPORTED":
            continue
        # a limit counts whether the evidence implies it or the reproduction declares it
        limits = sorted(set(_expected_limits(c)) | set((c.get("reproduction") or {}).get("limits") or []))
        if limits:
            out.append(Finding("claim-limits-plain-supported", f"claim {c['id']} has the limit(s) {limits} but the verdict is a plain SUPPORTED (use SUPPORTED_WITH_CONCERNS)"))
    return out


def rule_claim_author_script_executed(ledger):
    return [
        Finding("claim-author-script-executed", f"claim {c['id']} is {c['disposition']} using a PR-supplied script; a script the PR supplies is never executed to back REPRODUCED or FAILED")
        for c in _claims(ledger) if _backing(c) and (c.get("reproduction") or {}).get("command_provenance") == "pr_supplied_script"
    ]


def rule_claim_extraction_missing(ledger):
    if not (_completion(ledger) and _is_team(ledger)):
        return []
    status = (ledger.get("claims_extraction") or {}).get("status")
    if status in ("extracted", "none_found"):
        return []
    what = "has no claims_extraction" if status is None else "has claims_extraction status not_assessed"
    return [Finding("claim-extraction-missing", f"completion claimed but the report {what}; intake must extract the author's validation claims (or record none_found with the sources examined)")]


def rule_claim_extraction_inconsistent(ledger):
    extraction, claims = ledger.get("claims_extraction"), _claims(ledger)
    out = []
    if extraction is None:
        if claims:
            out.append(Finding("claim-extraction-inconsistent", "validation_claims is present but claims_extraction is absent"))
        return out
    status = extraction["status"]
    if status == "extracted" and not claims:
        out.append(Finding("claim-extraction-inconsistent", "claims_extraction status is extracted but validation_claims is empty or absent"))
    if status in ("none_found", "not_assessed") and claims:
        out.append(Finding("claim-extraction-inconsistent", f"claims_extraction status is {status} but validation_claims lists {len(claims)} claim(s)"))
    return out


def rule_claim_verifier_assessment_missing(ledger):
    if not (_completion(ledger) and _is_team(ledger)):
        return []
    return [
        Finding("claim-verifier-assessment-missing", f"completion claimed but claim {c['id']} ({c['disposition']}) has no verifier_assessment")
        for c in _claims(ledger) if _backing(c) and "verifier_assessment" not in c
    ]


def rule_claim_verifier_agent_mismatch(ledger):
    if not _is_team(ledger):
        return []
    verify = _stage(ledger, "verify")
    out = []
    for c in _claims(ledger):
        va = c.get("verifier_assessment")
        if not va:
            continue
        if not _ran(verify) or not verify.get("agent_id"):
            out.append(Finding("claim-verifier-agent-mismatch", f"claim {c['id']} has a verifier_assessment but the verify stage did not RAN with an agent"))
        elif _norm(va["agent_id"]) != _norm(verify["agent_id"]):
            out.append(Finding("claim-verifier-agent-mismatch", f"claim {c['id']} assessment is by {va['agent_id']!r}, not the verify stage's agent {verify['agent_id']!r}"))
    return out


def rule_claim_verifier_not_distinct(ledger):
    """Binding the executor to the execute stage and the assessor to the verify stage does not stop one agent doing both
    when no distinct verifier is claimed and the report is incomplete, so this rule is kept (see tests)."""
    return [
        Finding("claim-verifier-not-distinct", f"claim {c['id']} is assessed by the agent that executed its evidence ({c['verifier_assessment']['agent_id']!r})")
        for c in _claims(ledger)
        if _independent(c) and "verifier_assessment" in c
        and _norm(c["verifier_assessment"]["agent_id"]) == _norm(_evidence(c).get("executed_by_agent_id"))
    ]


def rule_claim_verifier_revision_mismatch(ledger):
    """Only for REPRODUCED and FAILED claims: a stale UNKNOWN claim may keep the verifier's assessment of the old head."""
    head = (ledger.get("target") or {}).get("head_revision")
    return [
        Finding("claim-verifier-revision-mismatch", f"claim {c['id']} verifier inspected revision {c['verifier_assessment']['revision_checked']!r}, not the target head {head!r}")
        for c in _claims(ledger)
        if _backing(c) and "verifier_assessment" in c and _differs(c["verifier_assessment"]["revision_checked"], head)
    ]


def rule_claim_reproduced_refuted_completion(ledger):
    if not _completion(ledger):
        return []
    return [
        Finding("claim-reproduced-refuted-completion", f"completion claimed but REPRODUCED claim {c['id']} has verifier verdict {c['verifier_assessment']['verdict']}")
        for c in _claims(ledger)
        if c["disposition"] == "REPRODUCED" and (c.get("verifier_assessment") or {}).get("verdict") in ("REFUTED", "INSUFFICIENT_EVIDENCE")
    ]


def rule_claim_failed_refuted_not_listed(ledger):
    """A FAILED claim the verifier REFUTED or found INSUFFICIENT is unsettled: under completion its id must be in outstanding_human_decisions."""
    if not _completion(ledger):
        return []
    decisions = ledger.get("outstanding_human_decisions") or []
    return [
        Finding("claim-failed-refuted-not-listed", f"completion claimed but FAILED claim {c['id']} has verifier verdict {c['verifier_assessment']['verdict']} and its id is not listed as a whole token in outstanding_human_decisions")
        for c in _claims(ledger)
        if c["disposition"] == "FAILED" and (c.get("verifier_assessment") or {}).get("verdict") in ("REFUTED", "INSUFFICIENT_EVIDENCE")
        and not _lists_claim(decisions, c["id"])
    ]


def _lists_claim(decisions, claim_id):
    pattern = re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(claim_id) + r"(?![A-Za-z0-9_-])", re.IGNORECASE)
    return any(pattern.search(d) for d in decisions)


def rule_claim_gap_not_listed(ledger):
    if not _completion(ledger):
        return []
    decisions = ledger.get("outstanding_human_decisions") or []
    return [
        Finding("claim-gap-not-listed", f"completion claimed but claim {c['id']} is {c['disposition']} and its id is not listed as a whole token in outstanding_human_decisions")
        for c in _claims(ledger) if c["disposition"] in CLAIM_GAPS and not _lists_claim(decisions, c["id"])
    ]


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
    rule_claim_id_duplicate,
    rule_claim_reproduced_not_attempted,
    rule_claim_reproduced_author_only,
    rule_claim_evidence_nontarget_kind,
    rule_claim_evidence_agent_mismatch,
    rule_claim_evidence_repo_mismatch,
    rule_claim_evidence_base_mismatch,
    rule_claim_evidence_stale_head,
    rule_claim_stale_evidence_not_unknown,
    rule_claim_reproduced_exit_nonzero,
    rule_claim_reproduced_empty_population,
    rule_claim_reproduced_has_defects,
    rule_claim_failed_evidence_inconsistent,
    rule_claim_failed_without_triage,
    rule_claim_failure_relabelled,
    rule_claim_exit_disposition_mismatch,
    rule_claim_evidence_wrong_check,
    rule_claim_evidence_tool_unrecognized,
    rule_claim_evidence_record_incomplete,
    rule_claim_unsupported_count_contradiction,
    rule_claim_count_mismatch,
    rule_claim_equivalent_scope_undisclosed,
    rule_claim_limits_undisclosed,
    rule_claim_limits_plain_supported,
    rule_claim_author_script_executed,
    rule_claim_extraction_missing,
    rule_claim_extraction_inconsistent,
    rule_claim_verifier_assessment_missing,
    rule_claim_verifier_agent_mismatch,
    rule_claim_verifier_not_distinct,
    rule_claim_verifier_revision_mismatch,
    rule_claim_reproduced_refuted_completion,
    rule_claim_gap_not_listed,
    rule_claim_failed_refuted_not_listed,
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
    claim_ran = any(_backing(c) and _independent(c) for c in _claims(ledger))
    if _completion(ledger) and not claim_ran and not any(c.get("target_executed") is True for c in ledger.get("checks") or []):
        out.append(Finding("completion-without-checks", "completion claimed but no check has target_executed true and no claim has independent evidence; fine for a documentation-only change, but no target check is claimed to have run"))
    if (ledger.get("claims_extraction") or {}).get("status") == "none_found":
        out.append(Finding("claims-none-found", "claims_extraction says none_found; the checker cannot tell that from a claim intake missed (omitted claims are not detectable)"))
    for c in _backing_independent(ledger):
        problem = _count_problem(c)
        if problem and "count_note" in c:
            out.append(Finding("claim-count-differs-noted", f"claim {c['id']} claimed count differs from the independent run ({problem} category {c['claimed_population']['category']!r}); only count_note explains it, read the note"))
    for c in _claims(ledger):
        if re.search(r"[0-9]", c["text"]) and "claimed_population" not in c:
            out.append(Finding("claim-count-not-recorded", f"claim {c['id']} text contains a number but no claimed_population is recorded, so the number is never compared"))
        if not _completion(ledger) and c["disposition"] == "REPRODUCED" and (c.get("verifier_assessment") or {}).get("verdict") in ("REFUTED", "INSUFFICIENT_EVIDENCE"):
            out.append(Finding("claim-reproduced-refuted-open", f"REPRODUCED claim {c['id']} has verifier verdict {c['verifier_assessment']['verdict']}; it cannot be completed as it stands"))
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
