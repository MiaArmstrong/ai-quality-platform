from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from jsonschema import Draft202012Validator

from orchestration.compiler import compile_system, load_json
from orchestration.context import ContextCompiler
from orchestration.provider_executor import ProviderRoleExecutor, RoleDispatchExecutor
from orchestration.providers.base import ExecutionResult, ExecutionTelemetry
from orchestration.runtime import MockRoleExecutor, OrchestrationEngine, SQLiteEventStore
from orchestration.semantic_validation import SemanticOutputValidator
from tests.qa_intake_support import (
    inputs_for,
    load_fixture_cases as load_cases,
    manifest_for,
    ref,
    valid_intake,
    verifier_result,
)


ROOT = Path(__file__).resolve().parents[1]


class OfflineThreeTierProvider:
    provider_id = "offline-synthetic"

    def __init__(self, case):
        self.case = case
        self.tiers = []
        self.config = SimpleNamespace(resolve_model=lambda tier: f"offline-{tier}")

    def execute(self, request):
        self.tiers.append((request.role_id, request.model_tier))
        if request.role_id == "requirements_analyst":
            artifacts = {"requirements_readiness": self.case["readiness"], "sources_of_record": self.case["sources"]}
        elif request.role_id == "intake_analyst":
            artifacts = {"qa_intake": valid_intake(self.case)}
        else:
            artifacts = {"verifier_result": verifier_result()}
        telemetry = ExecutionTelemetry(self.provider_id, f"offline-{request.model_tier}", 0, request.attempt, 0, 0, 0, 0.0)
        return ExecutionResult("success", "offline_fixture", artifacts, telemetry)


class DirectInvalidIntakeExecutor(MockRoleExecutor):
    """Exercises the runtime boundary without the provider adapter's validator."""

    def __init__(self, case):
        super().__init__()
        self.case = case

    def execute(self, **kwargs):
        if kwargs["role_id"] == "requirements_analyst":
            return {"outcome": "success", "reason_code": "offline_fixture", "artifacts": {"requirements_readiness": self.case["readiness"], "sources_of_record": self.case["sources"]}}
        if kwargs["role_id"] == "intake_analyst":
            return {"outcome": "success", "reason_code": "invalid_fixture", "artifacts": {"qa_intake": {"summary": "missing v2 fields"}}}
        return super().execute(**kwargs)


class RepairThenEscalateIntakeExecutor(DirectInvalidIntakeExecutor):
    def execute(self, **kwargs):
        if kwargs["role_id"] != "intake_analyst":
            return super().execute(**kwargs)
        if kwargs["attempt"] == 1:
            return {"outcome": "failure", "reason_code": "schema_validation_failed", "artifacts": {}, "raw_output": "{}", "validation_errors": ["offline mutation"]}
        inputs = inputs_for(self.case)
        artifact = valid_intake(self.case)
        conflict_ref = ref(inputs, "requirements_readiness", "/conflicts/0")
        artifact["classification"] = "NEEDS_CLARIFICATION"
        artifact["testability_concerns"] = [{"concern_id": "rounding", "description": "Conflict blocks expectations.", "blocking": True, "basis": "UPSTREAM_CONFLICT", "evidence_refs": [conflict_ref]}]
        artifact["escalation"] = {"requested": True, "reason_code": "CONFLICTING_UPSTREAM_EVIDENCE", "evidence_refs": [conflict_ref]}
        return {"outcome": "escalate", "reason_code": "conflict", "artifacts": {"qa_intake": artifact}}


class QAIntakeContractMigrationTests(unittest.TestCase):
    def test_v1_provenance_is_preserved_and_registry_uses_v2(self):
        v1 = load_json(ROOT / ".agents/artifact-contracts.v1.json")
        v2 = load_json(ROOT / ".agents/artifact-contracts.v2.json")
        self.assertEqual("artifact-contracts/v1", v1["schema_version"])
        self.assertEqual("artifact-contracts/v2", v2["schema_version"])
        self.assertEqual(".agents/artifact-contracts.v2.json", compile_system(ROOT).registry["artifact_contracts_file"])
        old = {"summary": "old", "classification": "READY_FOR_QA", "test_plan": [{"test_id": "t", "description": "d", "expected_result": "e"}], "risks": [], "sources_used": ["work_item"]}
        self.assertFalse(list(Draft202012Validator(v1["contracts"]["qa_intake"]).iter_errors(old)))
        self.assertTrue(list(Draft202012Validator(v2["contracts"]["qa_intake"]).iter_errors(old)))

    def test_enriched_fixture_is_canonical(self):
        case = load_cases()["explicit-calculator"]
        artifact = valid_intake(case)
        self.assertFalse(list(Draft202012Validator(compile_system(ROOT).artifact_contracts["qa_intake"]).iter_errors(artifact)))


class IntakeSemanticRuleTests(unittest.TestCase):
    def setUp(self):
        self.validator = SemanticOutputValidator()
        self.case = load_cases()["explicit-calculator"]
        self.inputs = inputs_for(self.case)
        self.manifest = manifest_for(self.inputs)

    def validate(self, intake, outcome="success", escalation=True):
        return self.validator.validate(role_id="intake_analyst", outcome=outcome, artifacts={"qa_intake": intake}, escalation_available=escalation, input_artifacts=self.inputs, input_evidence_manifest=self.manifest)

    def test_valid_typed_intake_passes(self):
        self.assertEqual("VALID", self.validate(valid_intake(self.case)).status)

    def test_pointer_must_match_active_hash_and_relevant_basis(self):
        wrong_hash = valid_intake(self.case)
        wrong_hash["test_plan"][0]["evidence_refs"][0]["content_hash"] = "0" * 64
        self.assertIn(self.validator.INTAKE_EVIDENCE_INVALID, self.validate(wrong_hash).rule_ids)
        unrelated = valid_intake(self.case)
        unrelated["test_plan"][0]["basis"] = "UPSTREAM_GAP"
        self.assertIn(self.validator.INTAKE_EVIDENCE_IRRELEVANT, self.validate(unrelated).rule_ids)
        whole_artifact = valid_intake(self.case)
        whole_artifact["test_plan"][0]["evidence_refs"] = [ref(self.inputs, "work_item", "")]
        self.assertIn(self.validator.INTAKE_EVIDENCE_IRRELEVANT, self.validate(whole_artifact).rule_ids)

    def test_planned_behavior_cannot_be_claimed_current(self):
        case = load_cases()["planned-vs-implemented"]
        inputs = inputs_for(case)
        artifact = valid_intake(case)
        artifact["test_plan"][0].update({"basis": "IMPLEMENTATION_STATUS", "scope_status": "CURRENT", "evidence_refs": [ref(inputs, "work_item", "/requirements/1")]})
        result = self.validator.validate(role_id="intake_analyst", outcome="success", artifacts={"qa_intake": artifact}, escalation_available=True, input_artifacts=inputs, input_evidence_manifest=manifest_for(inputs))
        self.assertIn(self.validator.INTAKE_IMPLEMENTATION_STATUS, result.rule_ids)

    def _status_claim(self, pointer, scope_status):
        case = load_cases()["planned-vs-implemented"]
        inputs = inputs_for(case)
        artifact = valid_intake(case)
        artifact["test_plan"][0].update({"basis": "IMPLEMENTATION_STATUS", "scope_status": scope_status, "evidence_refs": [ref(inputs, "work_item", pointer)]})
        return self.validator.validate(role_id="intake_analyst", outcome="success", artifacts={"qa_intake": artifact}, escalation_available=True, input_artifacts=inputs, input_evidence_manifest=manifest_for(inputs))

    def test_child_field_citation_cannot_bypass_implementation_status_guard(self):
        planned_child = self._status_claim("/requirements/1/text", "CURRENT")
        self.assertEqual("INVALID", planned_child.status)
        self.assertIn(self.validator.INTAKE_IMPLEMENTATION_STATUS, planned_child.rule_ids)
        self.assertIn(self.validator.INTAKE_IMPLEMENTATION_STATUS, self._status_claim("/requirements/1", "CURRENT").rule_ids)
        # Positive controls: matching status stays valid for the whole requirement and for a child field.
        self.assertEqual("VALID", self._status_claim("/requirements/0/text", "CURRENT").status)
        self.assertEqual("VALID", self._status_claim("/requirements/1/text", "PLANNED").status)

    def test_array_index_tokens_must_follow_rfc6901(self):
        self.assertEqual("VALID", self._status_claim("/requirements/0", "CURRENT").status)
        for pointer in ("/requirements/-1", "/requirements/01", "/requirements/+1", "/requirements/ 1", "/requirements/2", "/requirements/00"):
            with self.subTest(pointer=pointer):
                result = self._status_claim(pointer, "CURRENT")
                self.assertEqual("INVALID", result.status)
                self.assertIn(self.validator.INTAKE_EVIDENCE_INVALID, result.rule_ids)

    def test_pointer_escapes_are_unescaped_when_resolving(self):
        resolve = self.validator._resolve_evidence_reference
        inputs = {"doc": {"a/b": {"c~d": [10, 20]}}}
        manifest = {"doc": "h"}
        self.assertEqual(([10, 20], True), resolve({"artifact_type": "doc", "pointer": "/a~1b/c~0d", "content_hash": "h"}, inputs, manifest))
        self.assertEqual((20, True), resolve({"artifact_type": "doc", "pointer": "/a~1b/c~0d/1", "content_hash": "h"}, inputs, manifest))

    def _unknown_status_intake(self, scope_status):
        case = load_cases()["ambiguous-calculator"]
        inputs = inputs_for(case)
        self.assertEqual("UNKNOWN", case["work_item"]["requirements"][0]["status"])
        artifact = valid_intake(case)
        gap_ref = ref(inputs, "requirements_readiness", "/missing_information/0")
        artifact["classification"] = "NEEDS_CLARIFICATION"
        artifact["testability_concerns"] = [{"concern_id": "zero", "description": "Zero-divisor behavior is unspecified.", "blocking": True, "basis": "UPSTREAM_GAP", "evidence_refs": [gap_ref]}]
        artifact["test_plan"][0].update({"basis": "IMPLEMENTATION_STATUS", "scope_status": scope_status, "evidence_refs": [ref(inputs, "work_item", "/requirements/0")]})
        result = self.validator.validate(role_id="intake_analyst", outcome="success", artifacts={"qa_intake": artifact}, escalation_available=True, input_artifacts=inputs, input_evidence_manifest=manifest_for(inputs))
        return result

    def test_unknown_requirement_status_cannot_be_claimed_current_or_planned(self):
        for claimed in ("CURRENT", "PLANNED"):
            with self.subTest(claimed=claimed):
                result = self._unknown_status_intake(claimed)
                self.assertEqual("INVALID", result.status)
                self.assertIn(self.validator.INTAKE_IMPLEMENTATION_STATUS, result.rule_ids)
        # The contract's scope_status enum allows UNKNOWN, so the matching claim stays valid.
        self.assertEqual("VALID", self._unknown_status_intake("UNKNOWN").status)

    def _escalation_with_extra_ref(self, extra):
        case = load_cases()["conflicting-rounding"]
        inputs = inputs_for(case)
        conflict_ref = ref(inputs, "requirements_readiness", "/conflicts/0")
        artifact = valid_intake(case)
        artifact["classification"] = "NEEDS_CLARIFICATION"
        artifact["testability_concerns"] = [{"concern_id": "rounding", "description": "Conflict blocks test expectations.", "blocking": True, "basis": "UPSTREAM_CONFLICT", "evidence_refs": [conflict_ref]}]
        refs = [conflict_ref] + ([extra(inputs)] if extra else [])
        artifact["escalation"] = {"requested": True, "reason_code": "CONFLICTING_UPSTREAM_EVIDENCE", "evidence_refs": refs}
        return self.validator.validate(role_id="intake_analyst", outcome="escalate", artifacts={"qa_intake": artifact}, escalation_available=True, input_artifacts=inputs, input_evidence_manifest=manifest_for(inputs))

    def test_every_escalation_evidence_reference_must_resolve_with_active_hash(self):
        stale = self._escalation_with_extra_ref(lambda inputs: {**ref(inputs, "requirements_readiness", "/conflicts/0"), "content_hash": "0" * 64})
        missing = self._escalation_with_extra_ref(lambda inputs: ref(inputs, "requirements_readiness", "/conflicts/99"))
        for name, result in (("stale hash", stale), ("nonexistent pointer", missing)):
            with self.subTest(name):
                self.assertEqual("INVALID", result.status)
                self.assertIn(self.validator.INTAKE_EVIDENCE_INVALID, result.rule_ids)
        valid = self._escalation_with_extra_ref(lambda inputs: ref(inputs, "work_item", "/objective"))
        self.assertEqual("VALID", valid.status)
        self.assertEqual("VALID", self._escalation_with_extra_ref(None).status)

    def _boundary_case(self):
        case = copy.deepcopy(self.case)
        case["work_item"]["objective"] = {"text": "Validate arithmetic."}
        case["work_item"]["objective_history"] = ["older objective"]
        case["work_item"]["requirementsX"] = [{"status": "CURRENT", "text": "sibling"}]
        readiness = case["readiness"]
        item = {"description": "d", "blocks_readiness": False}
        readiness.update({
            "missing_information": [dict(item, gap_id="g")], "missing_information_old": [dict(item, gap_id="g")],
            "conflicts": [dict(item, conflict_id="c", sources=["work_item"])], "conflicts_archive": [dict(item, conflict_id="c", sources=["work_item"])],
            "blocking_conditions": ["b"], "blocking_conditions_x": ["b"],
            "candidate_tests": [{"test_id": "t", "description": "d", "expected_result": "e"}], "candidate_tests_old": [{"test_id": "t"}],
            "risks_notes": ["r"], "risks_notes_x": ["r"],
        })
        case["sources"]["sources_extra"] = ["x"]
        return case

    def _boundary_validate(self, basis, artifact_type, pointer, escalation_reason=None):
        case = self._boundary_case()
        inputs = inputs_for(case)
        artifact = valid_intake(case)
        outcome = "success"
        if escalation_reason is None:
            artifact["automation_considerations"][0].update({"basis": basis, "evidence_refs": [ref(inputs, artifact_type, pointer)]})
        else:
            artifact["escalation"] = {"requested": True, "reason_code": escalation_reason, "evidence_refs": [ref(inputs, artifact_type, pointer)]}
            outcome = "escalate"
        return self.validator.validate(role_id="intake_analyst", outcome=outcome, artifacts={"qa_intake": artifact}, escalation_available=True, input_artifacts=inputs, input_evidence_manifest=manifest_for(inputs))

    def test_evidence_relevance_and_escalation_rules_match_at_pointer_segment_boundaries(self):
        cases = [
            # (basis, artifact_type, pointer, qualifies)
            ("EXPLICIT_REQUIREMENT", "work_item", "/objective", True),
            ("EXPLICIT_REQUIREMENT", "work_item", "/objective/text", True),
            ("EXPLICIT_REQUIREMENT", "work_item", "/objective_history", False),
            ("EXPLICIT_REQUIREMENT", "work_item", "/requirements/0", True),
            ("EXPLICIT_REQUIREMENT", "work_item", "/requirements/0/text", True),
            ("EXPLICIT_REQUIREMENT", "work_item", "/requirementsX/0", False),
            ("IMPLEMENTATION_STATUS", "work_item", "/requirements/0/text", True),
            ("IMPLEMENTATION_STATUS", "work_item", "/requirementsX/0", False),
            ("UPSTREAM_GAP", "requirements_readiness", "/missing_information/0", True),
            ("UPSTREAM_GAP", "requirements_readiness", "/missing_information/0/description", True),
            ("UPSTREAM_GAP", "requirements_readiness", "/missing_information_old/0", False),
            ("UPSTREAM_CONFLICT", "requirements_readiness", "/conflicts/0", True),
            ("UPSTREAM_CONFLICT", "requirements_readiness", "/conflicts/0/description", True),
            ("UPSTREAM_CONFLICT", "requirements_readiness", "/conflicts_archive/0", False),
            ("UPSTREAM_BLOCKER", "requirements_readiness", "/blocking_conditions/0", True),
            ("UPSTREAM_BLOCKER", "requirements_readiness", "/blocking_conditions_x/0", False),
            ("UPSTREAM_BLOCKER", "requirements_readiness", "/missing_information_old/0", False),
            ("UPSTREAM_BLOCKER", "requirements_readiness", "/conflicts_archive/0", False),
            ("BOUNDARY_INFERENCE", "work_item", "/objective_history", False),
            ("BOUNDARY_INFERENCE", "requirements_readiness", "/candidate_tests/0", True),
            ("BOUNDARY_INFERENCE", "requirements_readiness", "/candidate_tests/0/test_id", True),
            ("BOUNDARY_INFERENCE", "requirements_readiness", "/candidate_tests_old/0", False),
            ("BOUNDARY_INFERENCE", "requirements_readiness", "/risks_notes/0", True),
            ("BOUNDARY_INFERENCE", "requirements_readiness", "/risks_notes_x/0", False),
            ("TESTABILITY_CONSTRAINT", "sources_of_record", "/sources/0", True),
            ("TESTABILITY_CONSTRAINT", "sources_of_record", "/sources_extra/0", False),
            ("TESTABILITY_CONSTRAINT", "work_item", "/objective_history", False),
            ("TESTABILITY_CONSTRAINT", "requirements_readiness", "/risks_notes_x/0", False),
        ]
        for basis, artifact_type, pointer, qualifies in cases:
            with self.subTest(basis=basis, pointer=pointer):
                result = self._boundary_validate(basis, artifact_type, pointer)
                self.assertNotIn(self.validator.INTAKE_EVIDENCE_INVALID, result.rule_ids)  # the pointer resolves, so this exercises relevance
                self.assertEqual(not qualifies, self.validator.INTAKE_EVIDENCE_IRRELEVANT in result.rule_ids)
        escalations = [
            ("CONFLICTING_UPSTREAM_EVIDENCE", "/conflicts/0", True),
            ("CONFLICTING_UPSTREAM_EVIDENCE", "/conflicts/0/description", True),
            ("CONFLICTING_UPSTREAM_EVIDENCE", "/conflicts_archive/0", False),
            ("REASONING_INSUFFICIENT", "/missing_information/0", True),
            ("REASONING_INSUFFICIENT", "/blocking_conditions/0", True),
            ("REASONING_INSUFFICIENT", "/missing_information_old/0", False),
            ("REASONING_INSUFFICIENT", "/blocking_conditions_x/0", False),
        ]
        for reason, pointer, qualifies in escalations:
            with self.subTest(escalation=reason, pointer=pointer):
                result = self._boundary_validate(None, "requirements_readiness", pointer, escalation_reason=reason)
                self.assertNotIn(self.validator.INTAKE_EVIDENCE_INVALID, result.rule_ids)
                self.assertEqual(not qualifies, self.validator.INTAKE_ESCALATION_INVALID in result.rule_ids)

    def test_pointer_helpers_enforce_segment_boundaries(self):
        within, container = self.validator._pointer_within, self.validator._requirement_container
        self.assertTrue(within("/objective", "/objective"))
        self.assertTrue(within("/objective/text", "/objective"))
        self.assertFalse(within("/objective_history", "/objective"))
        self.assertTrue(within("/requirements/0", "/requirements/"))
        self.assertFalse(within("/requirements/", "/requirements/") and within("/requirements", "/requirements/"))
        self.assertFalse(within("/requirementsX/0", "/requirements/"))
        self.assertEqual("/requirements/1", container("/requirements/1"))
        self.assertEqual("/requirements/1", container("/requirements/1/text"))
        for bad in ("/requirements/1x", "/requirements/1x/text", "/requirements/01", "/requirements/-1", "/requirements/", "/requirements", "/requirementsX/1"):
            with self.subTest(pointer=bad):
                self.assertIsNone(container(bad))

    def test_blocking_upstream_evidence_requires_needs_clarification(self):
        case = load_cases()["conflicting-rounding"]
        inputs = inputs_for(case)
        artifact = valid_intake(case)
        self.assertEqual("READY_FOR_QA", artifact["classification"])
        result = self.validator.validate(role_id="intake_analyst", outcome="success", artifacts={"qa_intake": artifact}, escalation_available=True, input_artifacts=inputs, input_evidence_manifest=manifest_for(inputs))
        self.assertIn(self.validator.INTAKE_CLASSIFICATION_CONFLICT, result.rule_ids)

    def _check(self, artifact, case=None, outcome="success", escalation=True):
        inputs = inputs_for(case or self.case)
        return self.validator.validate(role_id="intake_analyst", outcome=outcome, artifacts={"qa_intake": artifact}, escalation_available=escalation, input_artifacts=inputs, input_evidence_manifest=manifest_for(inputs))

    def test_single_upstream_blocking_signal_requires_needs_clarification(self):
        signals = {
            "verdict only": lambda r: r.update(verdict="NEEDS_INFO"),
            "blocked verdict only": lambda r: r.update(verdict="BLOCKED"),
            "conflict only": lambda r: r.update(conflicts=[{"conflict_id": "c", "description": "d", "sources": ["work_item"], "blocks_readiness": True}]),
            "missing information only": lambda r: r.update(missing_information=[{"gap_id": "g", "description": "d", "blocks_readiness": True}]),
            "blocking condition only": lambda r: r.update(blocking_conditions=["unresolved"]),
        }
        for name, mutate in signals.items():
            with self.subTest(name):
                case = copy.deepcopy(self.case)
                self.assertEqual("READY", case["readiness"]["verdict"])
                mutate(case["readiness"])
                artifact = valid_intake(case)
                self.assertEqual("READY_FOR_QA", artifact["classification"])
                self.assertIn(self.validator.INTAKE_CLASSIFICATION_CONFLICT, self._check(artifact, case).rule_ids)

    def test_non_blocking_upstream_readiness_does_not_force_needs_clarification(self):
        case = copy.deepcopy(self.case)
        case["readiness"]["conflicts"] = [{"conflict_id": "c", "description": "d", "sources": ["work_item"], "blocks_readiness": False}]
        self.assertNotIn(self.validator.INTAKE_CLASSIFICATION_CONFLICT, self._check(valid_intake(case), case).rule_ids)

    def test_ready_for_qa_cannot_contain_blocking_intake_claim(self):
        artifact = valid_intake(self.case)
        artifact["risks"] = [{"risk_id": "r", "description": "Blocking risk.", "blocking": True, "basis": "EXPLICIT_REQUIREMENT", "evidence_refs": [ref(self.inputs, "work_item", "/objective")]}]
        result = self._check(artifact)
        self.assertEqual("READY_FOR_QA", artifact["classification"])
        self.assertIn(self.validator.INTAKE_BLOCKING_CONFLICT, result.rule_ids)

    def test_needs_clarification_requires_a_blocking_intake_claim(self):
        artifact = valid_intake(self.case)
        artifact["classification"] = "NEEDS_CLARIFICATION"
        self.assertIn(self.validator.INTAKE_BLOCKING_CONFLICT, self._check(artifact).rule_ids)

    def test_escalate_outcome_requires_requested_escalation(self):
        artifact = valid_intake(self.case)
        self.assertEqual({"requested": False, "reason_code": "NONE", "evidence_refs": []}, artifact["escalation"])
        result = self._check(artifact, outcome="escalate")
        self.assertEqual("INVALID", result.status)
        self.assertIn(self.validator.INTAKE_ESCALATION_INVALID, result.rule_ids)

    def test_requested_escalation_requires_escalate_outcome(self):
        case = load_cases()["conflicting-rounding"]
        inputs = inputs_for(case)
        conflict_ref = ref(inputs, "requirements_readiness", "/conflicts/0")
        artifact = valid_intake(case)
        artifact["classification"] = "NEEDS_CLARIFICATION"
        artifact["testability_concerns"] = [{"concern_id": "rounding", "description": "Conflict blocks test expectations.", "blocking": True, "basis": "UPSTREAM_CONFLICT", "evidence_refs": [conflict_ref]}]
        artifact["escalation"] = {"requested": True, "reason_code": "CONFLICTING_UPSTREAM_EVIDENCE", "evidence_refs": [conflict_ref]}
        self.assertEqual("VALID", self._check(artifact, case, outcome="escalate").status)
        result = self._check(artifact, case, outcome="success")
        self.assertEqual("INVALID", result.status)
        self.assertIn(self.validator.INTAKE_ESCALATION_INVALID, result.rule_ids)

    def test_unrequested_escalation_must_use_reason_none(self):
        artifact = valid_intake(self.case)
        artifact["escalation"] = {"requested": False, "reason_code": "REASONING_INSUFFICIENT", "evidence_refs": []}
        result = self._check(artifact)
        self.assertEqual("INVALID", result.status)
        self.assertIn(self.validator.INTAKE_ESCALATION_INVALID, result.rule_ids)

    def test_provider_written_escalation_without_typed_support_is_rejected(self):
        artifact = valid_intake(self.case)
        artifact["escalation"] = {"requested": True, "reason_code": "REASONING_INSUFFICIENT", "evidence_refs": [ref(self.inputs, "work_item", "/objective")]}
        self.assertIn(self.validator.INTAKE_ESCALATION_INVALID, self.validate(artifact, outcome="escalate").rule_ids)

    def test_conflict_evidence_authorizes_one_available_escalation(self):
        case = load_cases()["conflicting-rounding"]
        inputs = inputs_for(case)
        conflict_ref = ref(inputs, "requirements_readiness", "/conflicts/0")
        artifact = valid_intake(case)
        artifact["classification"] = "NEEDS_CLARIFICATION"
        artifact["testability_concerns"] = [{"concern_id": "rounding", "description": "Conflict blocks test expectations.", "blocking": True, "basis": "UPSTREAM_CONFLICT", "evidence_refs": [conflict_ref]}]
        artifact["escalation"] = {"requested": True, "reason_code": "CONFLICTING_UPSTREAM_EVIDENCE", "evidence_refs": [conflict_ref]}
        result = self.validator.validate(role_id="intake_analyst", outcome="escalate", artifacts={"qa_intake": artifact}, escalation_available=True, input_artifacts=inputs, input_evidence_manifest=manifest_for(inputs))
        self.assertEqual("VALID", result.status)
        unavailable = self.validator.validate(role_id="intake_analyst", outcome="escalate", artifacts={"qa_intake": artifact}, escalation_available=False, input_artifacts=inputs, input_evidence_manifest=manifest_for(inputs))
        self.assertIn(self.validator.INTAKE_ESCALATION_INVALID, unavailable.rule_ids)


class ThreeTierWorkflowIntegrationTests(unittest.TestCase):
    def test_intake_node_manifest_covers_every_required_input_with_active_hash(self):
        case = load_cases()["explicit-calculator"]
        contexts = []

        class CapturingExecutor(DirectInvalidIntakeExecutor):
            def execute(self, **kwargs):
                if kwargs["role_id"] == "intake_analyst":
                    contexts.append(copy.deepcopy(kwargs["task_context"]))
                return super().execute(**kwargs)

        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteEventStore(Path(directory) / "runtime.db")
            try:
                engine = OrchestrationEngine(compile_system(ROOT), store, CapturingExecutor(case), workflow_id="qa-three-tier-demo")
                run_id = engine.start(case["work_item"])
                required = next(node for node in engine.workflow["nodes"] if node["id"] == "qa_intake")["requires"]
                self.assertGreaterEqual(len(required), 2)
                self.assertTrue(contexts)
                manifest = contexts[0]["workflow_context"]["input_evidence_manifest"]
                stored = {row[0]: row[1] for row in store.connection.execute("SELECT artifact_type,content_hash FROM artifacts WHERE run_id=? AND active=1", (run_id,))}
                self.assertEqual(sorted(required), sorted(item["artifact_type"] for item in manifest))
                for item in manifest:
                    self.assertEqual(stored[item["artifact_type"]], item["content_hash"])
            finally:
                store.close()

    def test_provider_backed_intake_uses_economy_and_stops_at_pending_gate(self):
        case = load_cases()["explicit-calculator"]
        compiled = compile_system(ROOT)
        provider = OfflineThreeTierProvider(case)
        provider_executor = ProviderRoleExecutor(ContextCompiler(ROOT, compiled), provider)
        dispatch = RoleDispatchExecutor(provider_executor, MockRoleExecutor(), {"requirements_analyst", "intake_analyst", "adversarial_verifier"})
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteEventStore(Path(directory) / "runtime.db")
            try:
                engine = OrchestrationEngine(compiled, store, dispatch, workflow_id="qa-three-tier-demo")
                run_id = engine.start(case["work_item"])
                run = store.run(run_id)
                gate = store.connection.execute("SELECT status FROM gates WHERE run_id=?", (run_id,)).fetchone()
                self.assertEqual(("qa_signoff", "AWAITING_HUMAN"), (run["current_node"], run["state"]))
                self.assertEqual("pending", gate[0])
                self.assertEqual(
                    [("requirements_analyst", "standard"), ("intake_analyst", "economy"), ("adversarial_verifier", "high_reasoning")],
                    provider.tiers,
                )
                intake = store.connection.execute(
                    "SELECT content_json FROM artifacts WHERE run_id=? AND artifact_type='qa_intake' AND active=1",
                    (run_id,),
                ).fetchone()
                self.assertEqual("qa-intake/v2", json.loads(intake[0])["contract_version"])
            finally:
                store.close()

    def test_runtime_rejects_noncanonical_intake_even_without_provider_adapter(self):
        case = load_cases()["explicit-calculator"]
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteEventStore(Path(directory) / "runtime.db")
            try:
                engine = OrchestrationEngine(compile_system(ROOT), store, DirectInvalidIntakeExecutor(case), workflow_id="qa-three-tier-demo")
                run_id = engine.start(case["work_item"])
                self.assertEqual("FAILED", store.run(run_id)["state"])
                self.assertIsNone(store.connection.execute("SELECT 1 FROM artifacts WHERE run_id=? AND artifact_type='qa_intake'", (run_id,)).fetchone())
            finally:
                store.close()

    def test_repaired_intake_cannot_escalate_to_standard(self):
        case = load_cases()["conflicting-rounding"]
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteEventStore(Path(directory) / "runtime.db")
            try:
                engine = OrchestrationEngine(compile_system(ROOT), store, RepairThenEscalateIntakeExecutor(case), workflow_id="qa-three-tier-demo")
                run_id = engine.start(case["work_item"])
                self.assertEqual("FAILED", store.run(run_id)["state"])
                tiers = [row[0] for row in store.connection.execute("SELECT tier FROM task_attempts WHERE run_id=? AND node_id='qa_intake' ORDER BY attempt", (run_id,))]
                self.assertEqual(["economy", "economy"], tiers)
                reason = store.connection.execute("SELECT outcome FROM task_attempts WHERE run_id=? AND node_id='qa_intake' ORDER BY attempt DESC LIMIT 1", (run_id,)).fetchone()[0]
                self.assertEqual("repaired_escalation_forbidden", reason)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
