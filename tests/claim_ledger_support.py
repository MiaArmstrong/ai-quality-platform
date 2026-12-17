"""Builders that turn a real evidence record into a stage-ledger claim (issue #14, PR 2).

The mapping is the one frozen in the tools/reproduce_claims.py docstring. It lives here,
in test support, so the documented mapping is executable and the end-to-end tests do not
hand-write evidence. Nothing here is a production helper: the orchestration runtime does not
run the tools, and a host agent that does must record the record itself.
"""
from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from tests.claims_support import LABEL, ROOT, SyntheticRepo

COMPLETE_EXAMPLE = ROOT / "tests/fixtures/qa_team_report_ledger.complete.example.v1.json"
TOOL = ROOT / "tools/reproduce_claims.py"
EXECUTOR, VERIFIER = "agent-b", "agent-c"


def run_tool_subprocess(repo: SyntheticRepo, command: str, base: str, head: str, *extra: str) -> tuple[int, dict[str, Any]]:
    """Run the real tool as a separate isolated interpreter (python -I) and parse its JSON record."""
    proc = subprocess.run(
        [sys.executable, "-I", str(TOOL), command, "--repository", LABEL, "--base", base, "--head", head,
         "--repo", str(repo.path), "--json", *extra],
        capture_output=True, text=True, env=repo.env, cwd=ROOT, shell=False,
    )
    return proc.returncode, json.loads(proc.stdout)


def evidence_from_record(record: dict[str, Any], executed_by: str = EXECUTOR, record_ref: str = "executor handoff artifact, section record",
                         execution_kind: str = "native_delegation") -> dict[str, Any]:
    """Map a claim-check-evidence/v1 record to a ledger `evidence` object (docstring mapping)."""
    evidence = {
        "source": "independent_run",
        "execution_kind": execution_kind,
        "executed_by_agent_id": executed_by,
        "ran_in": {k: record["ran_in"][k] for k in ("repository", "base_revision", "head_revision", "merge_base")},
        "tool": record["tool"],
        "tool_versions": record["tool_versions"],
        "exit_status": record["exit_status"],
        "observed_result": record["observed_result"],
        "changed_subset": record["changed_subset"],
        "check_config": record["check_config"],
        "defect_count": record["defect_count"],
        "unsupported_count": record["unsupported_count"],
        "record_ref": record_ref,
        "record_sha256": record["record_sha256"],
    }
    if record["population"] is not None:
        evidence["population"] = record["population"]
    return evidence


def claim_from_record(claim_id: str, record: dict[str, Any], disposition: str, *, kind: str, claimed: dict[str, Any] | None = None,
                      differences: str = "bounded equivalent of the author's check; see the evidence record for scope",
                      verdict: str | None = "SUPPORTED", limits: list[str] | None = None, **overrides: Any) -> dict[str, Any]:
    claim: dict[str, Any] = {
        "id": claim_id,
        "text": f"author claims the {record['check']} check passes",
        "source": "synthetic PR description",
        "scope": {"kind": kind},
        "expected_result": "the check reports no defects over a non-empty population",
        "reproduction": {
            "method": "bounded_equivalent", "command_provenance": "known_tool",
            "procedure": f"python -I tools/reproduce_claims.py {record['check']} --base BASE --head HEAD --json",
            "differences": differences,
        },
        "disposition": disposition,
        "evidence": evidence_from_record(record),
    }
    if limits:
        claim["reproduction"]["limits"] = limits
    if claimed:
        claim["claimed_population"] = claimed
    if verdict:
        claim["verifier_assessment"] = {"agent_id": VERIFIER, "verdict": verdict, "revision_checked": record["ran_in"]["head_revision"]}
    claim.update(overrides)
    return claim


def team_ledger(base: str, head: str, claims: list[dict[str, Any]], *, completion: bool = True, decisions: list[str] | None = None) -> dict[str, Any]:
    """The complete example, retargeted at a real synthetic repository's full revisions."""
    ledger = copy.deepcopy(json.loads(COMPLETE_EXAMPLE.read_text(encoding="utf-8")))
    ledger["completion_claimed"] = completion
    ledger["target"] = {"repository": LABEL, "base_revision": base, "head_revision": head}
    ledger["checks"][0]["ran_in"] = {"repository": LABEL, "revision": head}
    ledger["claims_extraction"] = {"status": "extracted", "sources_examined": ["synthetic PR description"], "extracted_by_stage": "intake"}
    ledger["validation_claims"] = claims
    ledger["outstanding_human_decisions"] = decisions or []
    return ledger
