from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping


SEMANTIC_VALIDATION_STATUSES = {"VALID", "INVALID", "WARNING"}
SEMANTIC_VALIDATION_SEVERITIES = {"ERROR", "WARNING"}


@dataclass(frozen=True)
class SemanticValidationFinding:
    rule_id: str
    artifact_type: str
    field_paths: tuple[str, ...]
    message: str
    severity: str
    repairable: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "artifact_type": self.artifact_type,
            "field_paths": list(self.field_paths),
            "message": self.message,
            "severity": self.severity,
            "repairable": self.repairable,
        }


@dataclass(frozen=True)
class SemanticValidationResult:
    status: str
    findings: tuple[SemanticValidationFinding, ...] = ()

    @property
    def rule_ids(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(item.rule_id for item in self.findings))

    @property
    def repairable(self) -> bool:
        errors = tuple(item for item in self.findings if item.severity == "ERROR")
        return bool(errors) and all(item.repairable for item in errors)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "rule_ids": list(self.rule_ids),
            "repairable": self.repairable,
            "findings": [item.as_dict() for item in self.findings],
        }


class SemanticOutputValidator:
    """Provider-neutral cross-field validation for schema-valid role outputs."""

    ARCHITECT_SUCCESS_WITH_ESCALATION = "architect_escalation_success_conflict/v1"
    ARCHITECT_ESCALATION_UNAVAILABLE = "architect_escalation_unavailable_tier/v1"
    REQUIREMENTS_READY_BLOCKED = "requirements_ready_with_blockers/v1"
    REQUIREMENTS_BLOCKED_EMPTY = "requirements_blocked_without_condition/v1"
    REQUIREMENTS_NEEDS_INFO_EMPTY = "requirements_needs_info_without_gap/v1"
    VERIFIER_REFUTED_EMPTY = "verifier_refuted_without_claim/v1"
    VERIFIER_SUPPORTED_CRITICAL = "verifier_supported_with_critical_concern/v1"
    VERIFIER_INSUFFICIENT_EMPTY = "verifier_insufficient_without_gap/v1"
    VERIFIER_CONCERNS_EMPTY = "verifier_concerns_without_concern/v1"
    INTAKE_CLASSIFICATION_CONFLICT = "qa_intake_classification_conflict/v2"
    INTAKE_BLOCKING_CONFLICT = "qa_intake_blocking_claim_conflict/v2"
    INTAKE_EVIDENCE_INVALID = "qa_intake_evidence_reference_invalid/v2"
    INTAKE_EVIDENCE_IRRELEVANT = "qa_intake_evidence_reference_irrelevant/v2"
    INTAKE_IMPLEMENTATION_STATUS = "qa_intake_implementation_status_conflict/v2"
    INTAKE_ESCALATION_INVALID = "qa_intake_escalation_not_locally_authorized/v2"

    def validate(
        self,
        *,
        role_id: str,
        outcome: str,
        artifacts: Mapping[str, Any],
        escalation_available: bool,
        input_artifacts: Mapping[str, Any] | None = None,
        input_evidence_manifest: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
    ) -> SemanticValidationResult:
        findings: list[SemanticValidationFinding] = []
        if role_id == "architect":
            design = artifacts.get("automation_design")
            if isinstance(design, Mapping) and design.get("escalation_requested") is True:
                if outcome == "success":
                    findings.append(SemanticValidationFinding(
                        rule_id=self.ARCHITECT_SUCCESS_WITH_ESCALATION,
                        artifact_type="automation_design",
                        field_paths=("$.outcome", "$.artifacts.automation_design.escalation_requested"),
                        message="A successful non-escalated Architect result cannot request escalation.",
                        severity="ERROR",
                        repairable=True,
                    ))
                if not escalation_available:
                    findings.append(SemanticValidationFinding(
                        rule_id=self.ARCHITECT_ESCALATION_UNAVAILABLE,
                        artifact_type="automation_design",
                        field_paths=("$.artifacts.automation_design.escalation_requested", "$.outcome"),
                        message="Architect requested escalation, but its role contract has no higher escalation tier.",
                        severity="ERROR",
                        repairable=True,
                    ))

        if role_id == "requirements_analyst":
            readiness = artifacts.get("requirements_readiness")
            if isinstance(readiness, Mapping):
                verdict = readiness.get("verdict")
                blocking_gaps = any(item.get("blocks_readiness") is True for item in readiness.get("missing_information", ()) if isinstance(item, Mapping))
                blocking_conflicts = any(item.get("blocks_readiness") is True for item in readiness.get("conflicts", ()) if isinstance(item, Mapping))
                concrete_conditions = any(str(item.get("description", "")).strip() for item in readiness.get("blocking_conditions", ()) if isinstance(item, Mapping))
                blockers = concrete_conditions or blocking_gaps or blocking_conflicts
                if verdict == "READY" and blockers:
                    findings.append(self._finding(self.REQUIREMENTS_READY_BLOCKED, "requirements_readiness", ("$.artifacts.requirements_readiness.verdict", "$.artifacts.requirements_readiness.blocking_conditions"), "READY cannot include a blocking gap, conflict, or condition."))
                if verdict == "BLOCKED" and not blockers:
                    findings.append(self._finding(self.REQUIREMENTS_BLOCKED_EMPTY, "requirements_readiness", ("$.artifacts.requirements_readiness.verdict", "$.artifacts.requirements_readiness.blocking_conditions"), "BLOCKED requires a concrete blocking condition."))
                meaningful_gaps = any(str(item.get("description", "")).strip() for item in readiness.get("missing_information", ()) if isinstance(item, Mapping))
                if verdict == "NEEDS_INFO" and not meaningful_gaps:
                    findings.append(self._finding(self.REQUIREMENTS_NEEDS_INFO_EMPTY, "requirements_readiness", ("$.artifacts.requirements_readiness.verdict", "$.artifacts.requirements_readiness.missing_information"), "NEEDS_INFO requires at least one unresolved information gap."))

        if role_id == "intake_analyst":
            intake = artifacts.get("qa_intake")
            if isinstance(intake, Mapping) and intake.get("contract_version") == "qa-intake/v2":
                inputs = input_artifacts or {}
                readiness = inputs.get("requirements_readiness", {})
                manifest = {str(item.get("artifact_type")): str(item.get("content_hash")) for item in input_evidence_manifest if isinstance(item, Mapping)}
                blocking_upstream = (
                    readiness.get("verdict") in {"NEEDS_INFO", "BLOCKED"}
                    or any(item.get("blocks_readiness") is True for item in readiness.get("missing_information", ()) if isinstance(item, Mapping))
                    or any(item.get("blocks_readiness") is True for item in readiness.get("conflicts", ()) if isinstance(item, Mapping))
                    or bool(readiness.get("blocking_conditions"))
                )
                blocking_intake = any(item.get("blocking") is True for field in ("risks", "dependencies", "testability_concerns") for item in intake.get(field, ()) if isinstance(item, Mapping))
                if blocking_upstream and intake.get("classification") != "NEEDS_CLARIFICATION":
                    findings.append(self._finding(self.INTAKE_CLASSIFICATION_CONFLICT, "qa_intake", ("$.artifacts.qa_intake.classification", "$.inputs.requirements_readiness.verdict"), "Blocking or unresolved upstream readiness evidence requires NEEDS_CLARIFICATION."))
                if intake.get("classification") == "READY_FOR_QA" and blocking_intake:
                    findings.append(self._finding(self.INTAKE_BLOCKING_CONFLICT, "qa_intake", ("$.artifacts.qa_intake.classification",), "READY_FOR_QA cannot contain a blocking intake claim."))
                if intake.get("classification") == "NEEDS_CLARIFICATION" and not blocking_intake:
                    findings.append(self._finding(self.INTAKE_BLOCKING_CONFLICT, "qa_intake", ("$.artifacts.qa_intake.classification",), "NEEDS_CLARIFICATION requires a concrete blocking intake claim."))

                claim_fields = ("test_plan", "risks", "dependencies", "testability_concerns", "automation_considerations")
                relevance = {
                    "EXPLICIT_REQUIREMENT": {"work_item": ("/objective", "/requirements/")},
                    "UPSTREAM_GAP": {"requirements_readiness": ("/missing_information/",)},
                    "UPSTREAM_CONFLICT": {"requirements_readiness": ("/conflicts/",)},
                    "UPSTREAM_BLOCKER": {"requirements_readiness": ("/blocking_conditions/", "/missing_information/", "/conflicts/")},
                    "BOUNDARY_INFERENCE": {"work_item": ("/objective", "/requirements/"), "requirements_readiness": ("/candidate_tests/", "/risks_notes/")},
                    "IMPLEMENTATION_STATUS": {"work_item": ("/requirements/",)},
                    "TESTABILITY_CONSTRAINT": {"work_item": ("/objective", "/requirements/"), "requirements_readiness": ("/missing_information/", "/conflicts/", "/blocking_conditions/", "/risks_notes/"), "sources_of_record": ("/sources/",)},
                }
                for field in claim_fields:
                    for index, claim in enumerate(intake.get(field, ())):
                        if not isinstance(claim, Mapping):
                            continue
                        basis = claim.get("basis")
                        for ref_index, ref in enumerate(claim.get("evidence_refs", ())):
                            path = f"$.artifacts.qa_intake.{field}[{index}].evidence_refs[{ref_index}]"
                            resolved, valid = self._resolve_evidence_reference(ref, inputs, manifest)
                            if not valid:
                                findings.append(self._finding(self.INTAKE_EVIDENCE_INVALID, "qa_intake", (path,), "Evidence reference must resolve against the supplied active artifact and content hash."))
                                continue
                            allowed = relevance.get(str(basis), {})
                            artifact_type, pointer = str(ref.get("artifact_type")), str(ref.get("pointer"))
                            if artifact_type not in allowed or not any(self._pointer_within(pointer, prefix) for prefix in allowed[artifact_type]):
                                findings.append(self._finding(self.INTAKE_EVIDENCE_IRRELEVANT, "qa_intake", (path,), f"Evidence path is not eligible for claim basis {basis}."))
                            if field == "test_plan" and artifact_type == "work_item" and self._pointer_within(pointer, "/requirements/"):
                                expected = claim.get("scope_status")
                                # A child-field citation (e.g. /requirements/1/text) is judged by its containing requirement.
                                container = self._requirement_container(pointer)
                                container_ref = {**ref, "pointer": container} if container else ref
                                container_value = self._resolve_evidence_reference(container_ref, inputs, manifest)[0]
                                actual = container_value.get("status") if isinstance(container_value, Mapping) else None
                                if actual in {"CURRENT", "PLANNED", "UNKNOWN"} and actual != expected:
                                    findings.append(self._finding(self.INTAKE_IMPLEMENTATION_STATUS, "qa_intake", (path, f"$.artifacts.qa_intake.{field}[{index}].scope_status"), "Implementation-status claim contradicts the typed upstream requirement status."))

                escalation = intake.get("escalation", {})
                requested = escalation.get("requested") is True
                reason = escalation.get("reason_code")
                refs = tuple(ref for ref in escalation.get("evidence_refs", ()) if isinstance(ref, Mapping))
                for ref_index, escalation_ref in enumerate(refs):
                    if not self._resolve_evidence_reference(escalation_ref, inputs, manifest)[1]:
                        findings.append(self._finding(self.INTAKE_EVIDENCE_INVALID, "qa_intake", (f"$.artifacts.qa_intake.escalation.evidence_refs[{ref_index}]",), "Evidence reference must resolve against the supplied active artifact and content hash."))
                eligible = False
                if reason == "CONFLICTING_UPSTREAM_EVIDENCE":
                    eligible = any(ref.get("artifact_type") == "requirements_readiness" and self._pointer_within(str(ref.get("pointer", "")), "/conflicts/") and self._resolve_evidence_reference(ref, inputs, manifest)[1] for ref in refs)
                elif reason == "REASONING_INSUFFICIENT":
                    eligible = any(ref.get("artifact_type") == "requirements_readiness" and any(self._pointer_within(str(ref.get("pointer", "")), base) for base in ("/missing_information/", "/blocking_conditions/")) and self._resolve_evidence_reference(ref, inputs, manifest)[1] for ref in refs)
                if requested != (outcome == "escalate") or (requested and (not escalation_available or not eligible)) or (not requested and reason != "NONE"):
                    findings.append(self._finding(self.INTAKE_ESCALATION_INVALID, "qa_intake", ("$.outcome", "$.artifacts.qa_intake.escalation"), "Intake escalation requires an available higher tier and locally validated typed upstream evidence."))

        if role_id == "adversarial_verifier":
            review = artifacts.get("verifier_result") or artifacts.get("adversarial_review")
            review_type = "verifier_result" if "verifier_result" in artifacts else "adversarial_review"
            if isinstance(review, Mapping):
                verdict = review.get("verdict")
                claims = review.get("challenged_claims", ())
                if verdict == "REFUTED" and not any(item.get("assessment") == "REFUTED" and str(item.get("claim", "")).strip() for item in claims if isinstance(item, Mapping)):
                    findings.append(self._finding(self.VERIFIER_REFUTED_EMPTY, review_type, (f"$.artifacts.{review_type}.verdict", f"$.artifacts.{review_type}.challenged_claims"), "REFUTED requires a concrete refuted claim."))
                if verdict == "SUPPORTED" and any(item.get("critical") is True for item in review.get("concerns", ()) if isinstance(item, Mapping)):
                    findings.append(self._finding(self.VERIFIER_SUPPORTED_CRITICAL, review_type, (f"$.artifacts.{review_type}.verdict", f"$.artifacts.{review_type}.concerns"), "SUPPORTED cannot contain a critical unresolved concern."))
                if verdict == "INSUFFICIENT_EVIDENCE" and not any(str(item).strip() for item in review.get("evidence_gaps", ())):
                    findings.append(self._finding(self.VERIFIER_INSUFFICIENT_EMPTY, review_type, (f"$.artifacts.{review_type}.verdict", f"$.artifacts.{review_type}.evidence_gaps"), "INSUFFICIENT_EVIDENCE requires a concrete evidence gap."))
                if verdict == "SUPPORTED_WITH_CONCERNS" and not any(str(item.get("description", "")).strip() for item in review.get("concerns", ()) if isinstance(item, Mapping)):
                    findings.append(self._finding(self.VERIFIER_CONCERNS_EMPTY, review_type, (f"$.artifacts.{review_type}.verdict", f"$.artifacts.{review_type}.concerns"), "SUPPORTED_WITH_CONCERNS requires at least one concern."))

        if any(item.severity == "ERROR" for item in findings):
            status = "INVALID"
        elif findings:
            status = "WARNING"
        else:
            status = "VALID"
        return SemanticValidationResult(status=status, findings=tuple(findings))

    @staticmethod
    def _finding(rule_id: str, artifact_type: str, field_paths: tuple[str, ...], message: str) -> SemanticValidationFinding:
        return SemanticValidationFinding(rule_id, artifact_type, field_paths, message, "ERROR", True)

    @staticmethod
    def _pointer_within(pointer: str, base: str) -> bool:
        """True when pointer is base or a descendant of it, matching only at JSON Pointer segment boundaries.

        A base ending in "/" names a collection and matches strict descendants only.
        """
        if base.endswith("/"):
            return pointer.startswith(base) and len(pointer) > len(base)
        return pointer == base or pointer.startswith(base + "/")

    @staticmethod
    def _requirement_container(pointer: str) -> str | None:
        """Return "/requirements/<index>" for a pointer at or below one requirement, else None."""
        match = re.fullmatch(r"(/requirements/(?:0|[1-9][0-9]*))(?:/.*)?", pointer, flags=re.DOTALL)
        return match.group(1) if match else None

    @staticmethod
    def _resolve_evidence_reference(ref: Mapping[str, Any], inputs: Mapping[str, Any], manifest: Mapping[str, str]) -> tuple[Any, bool]:
        artifact_type = str(ref.get("artifact_type", ""))
        pointer = str(ref.get("pointer", ""))
        if artifact_type not in inputs or manifest.get(artifact_type) != ref.get("content_hash"):
            return None, False
        value: Any = inputs[artifact_type]
        if pointer == "":
            return value, True
        if not pointer.startswith("/"):
            return None, False
        try:
            for raw in pointer[1:].split("/"):
                token = raw.replace("~1", "/").replace("~0", "~")
                if isinstance(value, Mapping):
                    value = value[token]
                elif isinstance(value, (list, tuple)):
                    if not re.fullmatch(r"0|[1-9][0-9]*", token) or int(token) >= len(value):
                        return None, False
                    value = value[int(token)]
                else:
                    return None, False
        except (KeyError, IndexError, ValueError, TypeError):
            return None, False
        return value, True
