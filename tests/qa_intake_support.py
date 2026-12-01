"""Shared offline fixtures for the qa_intake/v2 tests (synthetic data only)."""
from __future__ import annotations

import json
from pathlib import Path

from orchestration.runtime import content_hash

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_FILE = ROOT / "tests/fixtures/qa_intake_routing_cases.v1.json"


def load_fixture_cases():
    # Deliberately skips the evaluation tool's pilot/expansion case-ID authorization check; unit tests need every case.
    document = json.loads(FIXTURE_FILE.read_text(encoding="utf-8"))
    return {case["case_id"]: case for case in document["cases"]}


def inputs_for(case):
    return {"work_item": case["work_item"], "requirements_readiness": case["readiness"], "sources_of_record": case["sources"]}


def manifest_for(inputs):
    return [{"artifact_type": key, "content_hash": content_hash(value)} for key, value in inputs.items()]


def ref(inputs, artifact_type, pointer):
    return {"artifact_type": artifact_type, "pointer": pointer, "content_hash": content_hash(inputs[artifact_type])}


def valid_intake(case):
    inputs = inputs_for(case)
    scenarios = {item["scenario_id"]: item for item in case["rubric"]["critical_scenarios"]}
    test_plan = []
    for area in case["rubric"]["critical_test_areas"]:
        scenario = scenarios[area]
        artifact_type, pointer = scenario["artifact_type"], scenario["pointer"]
        basis = "EXPLICIT_REQUIREMENT" if artifact_type == "work_item" else ("UPSTREAM_CONFLICT" if pointer.startswith("/conflicts/") else "UPSTREAM_GAP")
        scope_status = "CURRENT"
        if artifact_type == "work_item" and pointer.startswith("/requirements/"):
            scope_status = inputs["work_item"]["requirements"][int(pointer.split("/")[2])]["status"]
        test_plan.append({"test_id": area, "test_area": area, "description": f"Exercise {area}.", "expected_result": " ".join(scenario["required_assertions"]), "basis": basis, "automation_candidacy": "AUTOMATED", "scope_status": scope_status, "evidence_refs": [ref(inputs, artifact_type, pointer)]})
    return {
        "contract_version": "qa-intake/v2",
        "summary": "Bounded intake grounded in supplied evidence.",
        "classification": "READY_FOR_QA",
        "test_plan": test_plan,
        "risks": [],
        "sources_used": ["work_item", "requirements_readiness", "sources_of_record"],
        "dependencies": [],
        "testability_concerns": [],
        "automation_considerations": [{"consideration_id": "objective", "description": "Objective checks are automatable.", "basis": "BOUNDARY_INFERENCE", "automation_candidacy": "AUTOMATED", "evidence_refs": [ref(inputs, "work_item", "/objective")]}],
        "escalation": {"requested": False, "reason_code": "NONE", "evidence_refs": []},
    }


def verifier_result():
    return {
        "verdict": "SUPPORTED",
        "summary": "The supplied artifacts support QA signoff review.",
        "challenged_claims": [{"claim": "The intake is evidence-bound.", "assessment": "SUPPORTED", "evidence_refs": ["qa_intake"]}],
        "evidence": [{"source": "qa_intake", "observation": "Canonical intake validation passed."}],
        "concerns": [],
        "unsupported_assumptions": [],
        "evidence_gaps": [],
        "recommended_next_action": "Request human QA signoff.",
    }
