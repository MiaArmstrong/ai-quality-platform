"""Offline-first infrastructure for the controlled three-tier QA evaluation.

This module supplies fixture loading, campaign budgeting, cost preflight,
blinding checks, and bounded comparison metrics.  Every mode except `--run` and
`--run-recovery` is offline: `--preflight-only` and the migration, binding and
reporting commands never call a provider.  `--run` and `--run-recovery` can start
real provider execution, but they refuse unless every guard passes.  `--run`
requires the explicit authorization environment variable (an API key alone never
authorizes).  `--run-recovery` is a separate command that REFUSES that campaign
flag and instead requires a persisted reconciliation and a separate unexpired,
unrevoked, unconsumed execution authorization.  Both require an explicit
persistent campaign database, `service_tier=default`, complete pricing and token
budgets, and a derived conservative cost ceiling within the authorized spend.
Tests exercise only a synthetic offline provider.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import random
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestration.compiler import compile_system
from orchestration.context import ContextCompiler
from orchestration.provider_executor import ProviderRoleExecutor, RoleDispatchExecutor
from orchestration.providers.openai import OpenAIProvider, OpenAIProviderConfig
from orchestration.providers.openai_schema import make_openai_structured_output_schema
from orchestration.runtime import OrchestrationEngine, SQLiteEventStore
from orchestration.semantic_validation import SemanticOutputValidator
from tools.demo_multi_role_provider import (
    MAX_SANITIZED_ITEMS,
    MAX_SANITIZED_TEXT_CHARS,
    DeterministicQAIntakeExecutor,
    _bounded_text,
    _redacted_text,
    sanitized_demo_report,
)


WORKFLOW_ID = "qa-three-tier-demo"
FAILED_RUN_STATUS = "FAILED_INCOMPLETE"
FIXTURE_FILE = ROOT / "tests/fixtures/qa_intake_routing_cases.v1.json"
PILOT_CASES = ("explicit-calculator", "conflicting-rounding", "planned-vs-implemented")
EXPANSION_CASES = ("ambiguous-calculator", "pagination-boundary")
CAMPAIGN_MAX_CALLS = 29
# Largest per-run call count the campaign authorizes (the natural run); the 5-call demo limit must not apply.
CAMPAIGN_MAX_CALLS_PER_RUN = 8
PERSISTED_REPORT_LIMIT_BYTES = 64_000  # complete_run refuses larger stored reports
CAMPAIGN_REPORT_LIMIT_BYTES = 48_000  # result section; leaves headroom for evaluation and accounting
EVALUATION_LIST_CAP = 20
MAX_INPUT_TOKENS = 32_000
MAX_OUTPUT_TOKENS = 4_096
EXPECTED_MODELS = {"economy": "gpt-5.6-luna", "standard": "gpt-5.6-terra", "high_reasoning": "gpt-5.6-sol"}
FORBIDDEN_VERIFIER_KEYS = {"arm", "arm_id", "model", "tier", "routing", "routing_events", "cost", "latency", "latency_ms"}
AUTHORIZATION_ENV = "AQP_RUN_OPENAI_THREE_TIER_EVAL"
AUTHORIZED_VALUE = "1"
SPEND_AUTHORIZATION_ENV = "AQP_OPENAI_THREE_TIER_MAX_SPEND_USD"
SERVICE_TIER_ENV = "AQP_OPENAI_SERVICE_TIER"
REQUIRED_SERVICE_TIER = "default"
SEED = 20260828
MODEL_CALL_CAPS = {"economy": 4, "standard": 10, "high_reasoning": 16}
RECOVERY_AUTHORIZATION_ENV = "AQP_OPENAI_THREE_TIER_RECOVERY_JSON"
RECOVERY_EXECUTION_ENV = "AQP_RUN_OPENAI_THREE_TIER_RECOVERY"
RECOVERY_EXECUTION_AUTHORIZATION_ENV = "AQP_OPENAI_THREE_TIER_RECOVERY_EXECUTION_JSON"
RECOVERY_AUTHORIZATION_MAX_LIFETIME = timedelta(minutes=60)
RECOVERY_AUTHORIZATION_CLOCK_SKEW = timedelta(seconds=30)
RECOVERY_DECISION = "ABANDONED_UNKNOWN_COST"
RECOVERY_COST_TREATMENT = "CONSERVATIVE_MAXIMUM"
RECOVERY_ORIGINAL_RESERVATION = "explicit-calculator:A:adversarial_verifier:1"
RECOVERY_SCENARIO = "explicit-calculator"
RECOVERY_ARM = "A"
RECOVERY_ROLE = "adversarial_verifier"
RECOVERY_TIER = "high_reasoning"
RECOVERY_MODEL = "gpt-5.6-sol"
RECOVERY_REPLACEMENT_COUNT = 1
RECOVERY_TOTAL_LIMIT = 30
RECOVERY_SOL_LIMIT = 17
RECOVERY_CONSERVATIVE_COST = 0.241920
RECOVERY_CAMPAIGN_EXPOSURE = 5.3266688
RECOVERY_HUMAN_SPEND = 6.0
RECOVERY_MIGRATION_ID = "campaign-reconciliation-v1"
RECOVERY_LIMITS_MIGRATION_ID = "campaign-reconciliation-limits-v2"
RECOVERY_AUTHORIZATION_MIGRATION_ID = "campaign-recovery-authorization-v3"
GATE_DISPOSITION_MIGRATION_ID = "campaign-gate-dispositions-v4"
GATE_DISPOSITION_ENV = "AQP_CAMPAIGN_GATE_DISPOSITION_JSON"
RECOVERY_ORIGINAL_TERRA_LIMIT = 10
RECOVERY_ORIGINAL_LUNA_LIMIT = 4
RECOVERY_ORIGINAL_CAMPAIGN_MAXIMUM = 5.0847488
RECOVERY_REVISED_TERRA_LIMIT = 10
RECOVERY_REVISED_LUNA_LIMIT = 4


@dataclass(frozen=True)
class RecoveryAuthorization:
    reconciliation_id: str
    approval_reference: str
    human_actor: str
    decision_timestamp: str
    reason: str
    evidence_summary: str
    blinded_input_hash: str
    rubric_hash: str
    original_reservation_key: str = RECOVERY_ORIGINAL_RESERVATION
    permitted_replacement_count: int = RECOVERY_REPLACEMENT_COUNT
    scenario: str = RECOVERY_SCENARIO
    arm: str = RECOVERY_ARM
    role: str = RECOVERY_ROLE
    tier: str = RECOVERY_TIER
    model: str = RECOVERY_MODEL
    revised_total_limit: int = RECOVERY_TOTAL_LIMIT
    revised_sol_limit: int = RECOVERY_SOL_LIMIT
    original_terra_limit: int = RECOVERY_ORIGINAL_TERRA_LIMIT
    original_luna_limit: int = RECOVERY_ORIGINAL_LUNA_LIMIT
    original_conservative_campaign_maximum: float = RECOVERY_ORIGINAL_CAMPAIGN_MAXIMUM
    revised_terra_limit: int = RECOVERY_REVISED_TERRA_LIMIT
    revised_luna_limit: int = RECOVERY_REVISED_LUNA_LIMIT
    revised_conservative_exposure: float = RECOVERY_CAMPAIGN_EXPOSURE
    human_spend_ceiling: float = RECOVERY_HUMAN_SPEND
    decision_type: str = RECOVERY_DECISION
    cost_treatment: str = RECOVERY_COST_TREATMENT
    conservative_cost_amount: float = RECOVERY_CONSERVATIVE_COST

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> "RecoveryAuthorization | None":
        raw = environ.get(RECOVERY_AUTHORIZATION_ENV)
        if not raw:
            return None
        try:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError
            required = {field.name for field in fields(cls)}
            if set(value) != required:
                raise ValueError
            authorization = cls(**value)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise CampaignBudgetExceeded("recovery authorization must be a valid, exact JSON object") from exc
        authorization.validate()
        return authorization

    def validate(self) -> None:
        exact = {
            "original_reservation_key": RECOVERY_ORIGINAL_RESERVATION,
            "permitted_replacement_count": 1,
            "scenario": RECOVERY_SCENARIO,
            "arm": RECOVERY_ARM,
            "role": RECOVERY_ROLE,
            "tier": RECOVERY_TIER,
            "model": RECOVERY_MODEL,
            "revised_total_limit": RECOVERY_TOTAL_LIMIT,
            "revised_sol_limit": RECOVERY_SOL_LIMIT,
            "original_terra_limit": RECOVERY_ORIGINAL_TERRA_LIMIT,
            "original_luna_limit": RECOVERY_ORIGINAL_LUNA_LIMIT,
            "original_conservative_campaign_maximum": RECOVERY_ORIGINAL_CAMPAIGN_MAXIMUM,
            "revised_terra_limit": RECOVERY_REVISED_TERRA_LIMIT,
            "revised_luna_limit": RECOVERY_REVISED_LUNA_LIMIT,
            "revised_conservative_exposure": RECOVERY_CAMPAIGN_EXPOSURE,
            "human_spend_ceiling": RECOVERY_HUMAN_SPEND,
            "decision_type": RECOVERY_DECISION,
            "cost_treatment": RECOVERY_COST_TREATMENT,
            "conservative_cost_amount": RECOVERY_CONSERVATIVE_COST,
        }
        for field, expected in exact.items():
            if getattr(self, field) != expected:
                raise CampaignBudgetExceeded(f"recovery authorization has unauthorized {field}")
        if not all(isinstance(getattr(self, field), str) and getattr(self, field).strip() for field in ("reconciliation_id", "approval_reference", "human_actor", "reason", "evidence_summary")):
            raise CampaignBudgetExceeded("recovery authorization requires human identity, approval, reason, and evidence")
        limits = {"reconciliation_id": 128, "approval_reference": 256, "human_actor": 128, "reason": 500, "evidence_summary": 1_000}
        if any(len(getattr(self, field).encode("utf-8")) > limit for field, limit in limits.items()):
            raise CampaignBudgetExceeded("recovery authorization text exceeds its bounded reporting limit")
        for field in ("blinded_input_hash", "rubric_hash"):
            value = getattr(self, field)
            if not isinstance(value, str) or len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
                raise CampaignBudgetExceeded(f"recovery authorization requires a lowercase SHA-256 {field}")
        try:
            parsed = datetime.fromisoformat(self.decision_timestamp.replace("Z", "+00:00"))
        except (TypeError, ValueError) as exc:
            raise CampaignBudgetExceeded("recovery decision timestamp must be ISO-8601") from exc
        if parsed.tzinfo is None:
            raise CampaignBudgetExceeded("recovery decision timestamp must include a timezone")


@dataclass(frozen=True)
class RecoveryExecutionAuthorization:
    authorization_id: str
    issued_at: str
    expires_at: str
    human_actor: str
    approval_reference: str
    reconciliation_id: str
    original_reservation_key: str
    scenario: str
    arm: str
    role: str
    tier: str
    model: str
    blinded_input_hash: str
    rubric_hash: str
    permitted_replacement_count: int
    permitted_repair_count: int
    input_token_limit: int
    output_token_limit: int
    service_tier: str
    total_exposure_limit: int
    sol_exposure_limit: int
    terra_exposure_limit: int
    luna_exposure_limit: int
    conservative_exposure_ceiling: float
    human_spend_ceiling: float

    @classmethod
    def from_environment(cls, environ: Mapping[str, str], *, now: datetime | None = None) -> "RecoveryExecutionAuthorization | None":
        raw = environ.get(RECOVERY_EXECUTION_AUTHORIZATION_ENV)
        if not raw:
            return None
        try:
            value = json.loads(raw)
            if not isinstance(value, dict) or set(value) != {item.name for item in fields(cls)}:
                raise ValueError
            authorization = cls(**value)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise CampaignBudgetExceeded("recovery execution authorization must be a valid, exact JSON object") from exc
        authorization.validate(now=now)
        return authorization

    @staticmethod
    def _utc(value: str, field_name: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (TypeError, ValueError) as exc:
            raise CampaignBudgetExceeded(f"{field_name} must be an ISO-8601 UTC timestamp") from exc
        if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
            raise CampaignBudgetExceeded(f"{field_name} must be a timezone-aware UTC timestamp")
        return parsed.astimezone(timezone.utc)

    def validate(self, *, now: datetime | None = None) -> None:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() != timedelta(0):
            raise CampaignBudgetExceeded("authorization validation clock must be timezone-aware UTC")
        issued = self._utc(self.issued_at, "issued_at")
        expires = self._utc(self.expires_at, "expires_at")
        if expires <= issued:
            raise CampaignBudgetExceeded("recovery execution authorization expires_at must be after issued_at")
        if expires - issued > RECOVERY_AUTHORIZATION_MAX_LIFETIME:
            raise CampaignBudgetExceeded("recovery execution authorization lifetime exceeds 60 minutes")
        if issued > current + RECOVERY_AUTHORIZATION_CLOCK_SKEW:
            raise CampaignBudgetExceeded("recovery execution authorization issued_at is materially in the future")
        if current >= expires:
            raise CampaignBudgetExceeded("recovery execution authorization is expired")
        strings = ("authorization_id", "human_actor", "approval_reference", "reconciliation_id")
        if not all(isinstance(getattr(self, name), str) and getattr(self, name).strip() for name in strings):
            raise CampaignBudgetExceeded("recovery execution authorization requires identity, actor, approval, and reconciliation")
        expected = {
            "original_reservation_key": RECOVERY_ORIGINAL_RESERVATION, "scenario": RECOVERY_SCENARIO, "arm": RECOVERY_ARM,
            "role": RECOVERY_ROLE, "tier": RECOVERY_TIER, "model": RECOVERY_MODEL,
            "permitted_replacement_count": 1, "permitted_repair_count": 1,
            "input_token_limit": MAX_INPUT_TOKENS, "output_token_limit": MAX_OUTPUT_TOKENS,
            "service_tier": REQUIRED_SERVICE_TIER, "total_exposure_limit": RECOVERY_TOTAL_LIMIT,
            "sol_exposure_limit": RECOVERY_SOL_LIMIT, "terra_exposure_limit": RECOVERY_REVISED_TERRA_LIMIT,
            "luna_exposure_limit": RECOVERY_REVISED_LUNA_LIMIT,
            "conservative_exposure_ceiling": RECOVERY_CAMPAIGN_EXPOSURE, "human_spend_ceiling": RECOVERY_HUMAN_SPEND,
        }
        for name, value in expected.items():
            actual = getattr(self, name)
            if actual != value or isinstance(actual, bool) or (isinstance(value, int) and not isinstance(actual, int)) or (isinstance(value, float) and not isinstance(actual, (int, float))):
                raise CampaignBudgetExceeded(f"recovery execution authorization has unauthorized {name}")
        for name in ("blinded_input_hash", "rubric_hash"):
            value = getattr(self, name)
            if not isinstance(value, str) or len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
                raise CampaignBudgetExceeded(f"recovery execution authorization requires a lowercase SHA-256 {name}")

    def validate_binding(self, reconciliation: RecoveryAuthorization) -> None:
        bindings = ("reconciliation_id", "original_reservation_key", "scenario", "arm", "role", "tier", "model", "blinded_input_hash", "rubric_hash", "permitted_replacement_count", "human_spend_ceiling")
        if any(getattr(self, name) != getattr(reconciliation, name) for name in bindings):
            raise CampaignBudgetExceeded("recovery execution authorization differs from the persisted reconciliation binding")


@dataclass(frozen=True)
class CampaignGateDisposition:
    campaign_run_key: str
    scenario: str
    arm: str
    workflow_state: str
    gate_id: str
    gate_name: str
    gate_type: str
    stored_gate_status: str
    gate_evidence_hash: str
    report_snapshot_hash: str
    verifier_snapshot_hash: str
    human_actor: str
    decision: str
    rationale: str
    decision_reference: str
    decided_at: str

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> "CampaignGateDisposition | None":
        raw = environ.get(GATE_DISPOSITION_ENV)
        if not raw:
            return None
        try:
            value = json.loads(raw)
            if not isinstance(value, dict) or set(value) != {item.name for item in fields(cls)}:
                raise ValueError
            disposition = cls(**value)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise CampaignBudgetExceeded("gate disposition must be a valid, exact JSON object") from exc
        disposition.validate()
        return disposition

    def validate(self) -> None:
        required = (
            "campaign_run_key", "scenario", "arm", "workflow_state", "gate_id", "gate_name", "gate_type",
            "stored_gate_status", "human_actor", "rationale", "decision_reference",
        )
        if not all(isinstance(getattr(self, name), str) and getattr(self, name).strip() for name in required):
            raise CampaignBudgetExceeded("gate disposition requires complete identity, evidence, actor, and rationale")
        if self.decision not in {"APPROVE", "NEEDS_REWORK", "REJECT"}:
            raise CampaignBudgetExceeded("gate disposition decision is not supported")
        if self.stored_gate_status != "pending" or self.workflow_state != "AWAITING_HUMAN":
            raise CampaignBudgetExceeded("gate disposition must bind a historical pending human gate")
        for name in ("gate_evidence_hash", "report_snapshot_hash", "verifier_snapshot_hash"):
            value = getattr(self, name)
            if not isinstance(value, str) or len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
                raise CampaignBudgetExceeded(f"gate disposition requires a lowercase SHA-256 {name}")
        try:
            decided = datetime.fromisoformat(self.decided_at.replace("Z", "+00:00"))
        except (TypeError, ValueError) as exc:
            raise CampaignBudgetExceeded("gate disposition timestamp must be ISO-8601 UTC") from exc
        if decided.tzinfo is None or decided.utcoffset() != timedelta(0):
            raise CampaignBudgetExceeded("gate disposition timestamp must be timezone-aware UTC")


@dataclass
class ExecutionScope:
    """Command-scoped provider authorization, independent of aggregate quotas."""

    mode: str
    allowed_run_keys: frozenset[str]
    allowed_provider_attempts: frozenset[tuple[str, str, str, str, str, int]]
    reconciliation_id: str | None = None
    original_reservation_key: str | None = None
    permitted_replacement_count: int = 0
    permitted_repair_count: int = 0
    dispatched_attempts: set[tuple[str, str, str, str, str, int]] = field(default_factory=set)
    repair_authorized_from: tuple[str, str, str, str, str, int] | None = None
    complete: bool = False

    def assert_allows(self, *, run_key: str, role_id: str, task_id: str, tier: str, model: str, attempt: int) -> tuple[str, str, str, str, str, int]:
        identity = (run_key, role_id, task_id, tier, model, attempt)
        if self.complete:
            raise CampaignBudgetExceeded("execution scope is already complete")
        if run_key not in self.allowed_run_keys or identity not in self.allowed_provider_attempts:
            raise CampaignScopeRefusal("provider attempt is outside the current command execution scope")
        if identity in self.dispatched_attempts:
            raise CampaignBudgetExceeded("provider attempt identity has already been dispatched in this command")
        if attempt == 2 and self.mode == "recovery_only" and self.repair_authorized_from is None:
            raise CampaignBudgetExceeded("recovery attempt 2 lacks result-bound repair authorization")
        return identity

    def record_dispatch(self, identity: tuple[str, str, str, str, str, int]) -> None:
        if identity in self.dispatched_attempts:
            raise CampaignBudgetExceeded("provider attempt identity has already been dispatched in this command")
        self.dispatched_attempts.add(identity)

    def mark_complete(self) -> None:
        self.complete = True

    def authorize_repair(self, identity: tuple[str, str, str, str, str, int]) -> None:
        if self.mode != "recovery_only" or identity[-1] != 1 or identity not in self.dispatched_attempts:
            raise CampaignBudgetExceeded("repair authorization must derive from the dispatched replacement result")
        self.repair_authorized_from = identity


def recovery_execution_scope(authorization: RecoveryExecutionAuthorization) -> ExecutionScope:
    run_key = f"{authorization.scenario}:{authorization.arm}"
    attempts = frozenset(
        (run_key, authorization.role, "adversarial_verify", authorization.tier, authorization.model, attempt)
        for attempt in (1, 2)
    )
    return ExecutionScope(
        mode="recovery_only",
        allowed_run_keys=frozenset({run_key}),
        allowed_provider_attempts=attempts,
        reconciliation_id=authorization.reconciliation_id,
        original_reservation_key=authorization.original_reservation_key,
        permitted_replacement_count=authorization.permitted_replacement_count,
        permitted_repair_count=authorization.permitted_repair_count,
    )


def campaign_execution_scope(run_key: str, provider_roles: set[str]) -> ExecutionScope:
    candidates = {
        "requirements_analyst": (("requirements_analysis", "standard", 1), ("requirements_analysis", "standard", 2), ("requirements_analysis", "high_reasoning", 2), ("requirements_analysis", "high_reasoning", 3)),
        "intake_analyst": (("qa_intake", "economy", 1), ("qa_intake", "standard", 2), ("qa_intake", "standard", 3)),
        "adversarial_verifier": (("adversarial_verify", "high_reasoning", 1), ("adversarial_verify", "high_reasoning", 2)),
    }
    attempts = {
        (run_key, role, task, tier, EXPECTED_MODELS[tier], attempt)
        for role in provider_roles
        for task, tier, attempt in candidates[role]
    }
    return ExecutionScope(mode="campaign", allowed_run_keys=frozenset({run_key}), allowed_provider_attempts=frozenset(attempts))


def load_cases() -> dict[str, dict[str, Any]]:
    document = json.loads(FIXTURE_FILE.read_text(encoding="utf-8"))
    if tuple(document["pilot_case_ids"]) != PILOT_CASES or tuple(document["expansion_case_ids"]) != EXPANSION_CASES:
        raise ValueError("evaluation case authorization does not match the approved three-case pilot")
    return {case["case_id"]: case for case in document["cases"]}


def paired_plan(seed: int) -> dict[str, Any]:
    rng = random.Random(seed)
    cases = []
    for case_id in PILOT_CASES:
        arms = ["A", "B"]
        rng.shuffle(arms)
        cases.append({"case_id": case_id, "arm_order": arms})
    return {"seed": seed, "dataset_kind": "controlled evaluation pilot", "cases": cases}


def blinded_verifier_context(*, inputs: Mapping[str, Any], workflow_context: Mapping[str, Any]) -> dict[str, Any]:
    context = {
        "workflow_id": workflow_context.get("workflow_id"),
        "node_id": workflow_context.get("node_id"),
        "input_evidence_manifest": workflow_context.get("input_evidence_manifest", []),
    }
    result = {"inputs": dict(inputs), "workflow_context": context}
    forbidden = _find_forbidden_keys(result)
    if forbidden:
        raise ValueError(f"verifier context exposes forbidden evaluation metadata: {sorted(forbidden)}")
    return result


def _normalized_key(key: Any) -> str:
    """Case and separator insensitive form, so `arm-id`, `ArmId` and `arm_id` are one key."""
    return "".join(character for character in str(key).casefold() if character.isalnum())


_NORMALIZED_FORBIDDEN_KEYS = {_normalized_key(name) for name in FORBIDDEN_VERIFIER_KEYS}


def _find_forbidden_keys(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, Mapping):
        for key, item in value.items():
            if _normalized_key(key) in _NORMALIZED_FORBIDDEN_KEYS:
                found.add(str(key))
            found.update(_find_forbidden_keys(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.update(_find_forbidden_keys(item))
    return found


@dataclass(frozen=True)
class CallMix:
    luna: int
    terra: int
    sol: int

    @property
    def total(self) -> int:
        return self.luna + self.terra + self.sol

    def as_dict(self) -> dict[str, int]:
        return {EXPECTED_MODELS["economy"]: self.luna, EXPECTED_MODELS["standard"]: self.terra, EXPECTED_MODELS["high_reasoning"]: self.sol}


def _call_cost(model: str, rates: Mapping[str, Any]) -> float:
    required = ("input_per_million", "cached_input_per_million", "cache_write_per_million", "output_per_million")
    values = []
    for key in required:
        value = rates.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
            raise ValueError(f"pricing for {model} requires finite non-negative {key}")
        values.append(float(value))
    conservative_input_rate = max(values[:3])
    return (MAX_INPUT_TOKENS * conservative_input_rate + MAX_OUTPUT_TOKENS * values[3]) / 1_000_000


def conservative_campaign_ceiling(pricing: Mapping[str, Any]) -> tuple[CallMix, float, dict[str, float]]:
    costs = {model: _call_cost(model, pricing.get(model, {})) for model in EXPECTED_MODELS.values()}
    economy, standard, high = (costs[EXPECTED_MODELS[tier]] for tier in ("economy", "standard", "high_reasoning"))
    # Intake may escalate directly, then use one same-tier repair at standard.
    # A repaired economy response is never trusted to request escalation.
    intake_paths = ((1, 2),)  # Luna, Terra.
    ra_paths = ((2, 1), (1, 2))  # Terra, Sol.
    intake_mix = max(intake_paths, key=lambda path: path[0] * economy + path[1] * standard)
    ra_mix = max(ra_paths, key=lambda path: path[0] * standard + path[1] * high)
    # Three paired cases: each has two verifier calls per arm (4 Sol) and one
    # provider Intake path.  One natural run adds RA, Intake, and 2 Sol verifier calls.
    mix = CallMix(
        luna=3 * intake_mix[0] + intake_mix[0],
        terra=3 * intake_mix[1] + intake_mix[1] + ra_mix[0],
        sol=3 * 4 + 2 + ra_mix[1],
    )
    if mix.total != CAMPAIGN_MAX_CALLS:
        raise AssertionError(f"legal call-path enumeration produced {mix.total}, expected {CAMPAIGN_MAX_CALLS}")
    ceiling = mix.luna * economy + mix.terra * standard + mix.sol * high
    return mix, ceiling, costs


def legal_campaign_call_mixes() -> list[CallMix]:
    """Enumerate all 29-call model mixes allowed by the approved routing paths."""
    mixes = set()
    for ra_terra, ra_sol in ((2, 1), (1, 2)):
        mixes.add((4, 8 + ra_terra, 14 + ra_sol))
    return [CallMix(*values) for values in sorted(mixes)]


def _existing_campaign_state(path: Path | None, authorized_spend: float | None, recovery_authorization: RecoveryAuthorization | None = None) -> tuple[dict[str, Any], list[str]]:
    empty = {"actual_observed_cost": 0.0, "observed_cost_complete": True, "remaining_authorized_spend": authorized_spend, "reservation_count": 0, "reservations_by_tier": {}}
    if path is None or not Path(path).exists():
        return empty, []
    try:
        connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "call_reservations" not in tables:
            return empty, []
        rows = connection.execute("SELECT reservation_key,tier,status,estimated_cost FROM call_reservations WHERE status <> 'ROLLED_BACK'").fetchall()
        reconciliation = None
        if recovery_authorization is not None:
            if not RECOVERY_TABLES.issubset(tables):
                return empty, ["recovery authorization requires the reviewed recovery schema migration"]
            if not _recovery_schema_valid(connection, require_limits_v2=True):
                return empty, ["recovery authorization requires the reviewed reconciliation-limits-v2 schema"]
            reconciliation = connection.execute("SELECT * FROM campaign_reconciliations WHERE reconciliation_id=? AND original_reservation_key=?", (recovery_authorization.reconciliation_id, recovery_authorization.original_reservation_key)).fetchone()
    except sqlite3.Error as exc:
        return empty, [f"campaign database cannot be validated: {exc.__class__.__name__}"]
    finally:
        if "connection" in locals():
            connection.close()
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["tier"]] = counts.get(row["tier"], 0) + 1
    errors = []
    total_limit = recovery_authorization.revised_total_limit if reconciliation is not None else CAMPAIGN_MAX_CALLS
    model_caps = dict(MODEL_CALL_CAPS)
    if reconciliation is not None:
        model_caps[RECOVERY_TIER] = recovery_authorization.revised_sol_limit
    if len(rows) > total_limit:
        errors.append("persistent campaign accounting exceeds the total call ceiling")
    for tier, count in counts.items():
        if tier not in model_caps or count > model_caps[tier]:
            errors.append(f"persistent campaign accounting exceeds the {tier} model ceiling")
    if any(row["status"] == "DISPATCHED" for row in rows):
        approved = reconciliation is not None and any(row["reservation_key"] == recovery_authorization.original_reservation_key and row["status"] == "DISPATCHED" and row["estimated_cost"] is None for row in rows)
        if not approved:
            errors.append("persistent campaign accounting contains an unresolved dispatched attempt")
    complete = all(row["status"] == "FINALIZED" and row["estimated_cost"] is not None for row in rows)
    observed = sum(float(row["estimated_cost"]) for row in rows) if complete else (0.0 if not rows else None)
    remaining = authorized_spend - observed if authorized_spend is not None and observed is not None else None
    if remaining is not None and remaining < 0:
        errors.append("observed campaign cost exceeds the authorized spend ceiling")
    unresolved_exposure = float(reconciliation["conservative_cost_amount"]) if reconciliation is not None else 0.0
    return {"actual_observed_cost": observed, "observed_cost_complete": complete, "remaining_authorized_spend": remaining, "reservation_count": len(rows), "reservations_by_tier": counts, "recovery_authorized": reconciliation is not None, "conservative_unresolved_exposure": unresolved_exposure}, errors


def input_estimator_available() -> bool:
    """Whether the optional tiktoken input-token estimator can be imported."""
    return importlib.util.find_spec("tiktoken") is not None


def campaign_preflight(
    environ: Mapping[str, str] | None = None,
    *,
    campaign_db_path: Path | None = None,
    run_requested: bool = False,
    preflight_only: bool = True,
) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    compiled = compile_system(ROOT)
    provider = compiled.registry["providers"]["openai"]
    models = {tier: env.get(name) for tier, name in provider["model_env"].items()}
    errors = []
    execution_errors = []
    recovery_authorization = None
    try:
        recovery_authorization = RecoveryAuthorization.from_environment(env)
    except CampaignBudgetExceeded as exc:
        execution_errors.append(str(exc))
    if models != EXPECTED_MODELS:
        errors.append("economy, standard, and high_reasoning must resolve to the approved Luna, Terra, and Sol models")
    try:
        max_input = int(env.get(provider["max_input_tokens_env"], ""))
        max_output = int(env.get(provider["max_output_tokens_env"], ""))
    except ValueError:
        max_input = max_output = 0
    if max_input != MAX_INPUT_TOKENS or max_output != MAX_OUTPUT_TOKENS:
        errors.append("token budgets must equal 32000 input and 4096 output")
    configured_service_tier = env.get(provider.get("service_tier_env", SERVICE_TIER_ENV))
    effective_service_tier = configured_service_tier
    standard_pricing_guaranteed = effective_service_tier == REQUIRED_SERVICE_TIER
    if not standard_pricing_guaranteed:
        errors.append("three-tier campaign requires explicit service_tier=default; missing, auto, flex, priority, and other tiers are refused")
    pricing = None
    try:
        pricing = json.loads(env.get(provider["pricing_env"], ""))
        if not isinstance(pricing, dict):
            raise ValueError("pricing must be an object")
        mix, ceiling, per_call = conservative_campaign_ceiling(pricing)
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        errors.append(str(exc))
        mix, ceiling, per_call = CallMix(0, 0, 0), None, {}
    structured_output_compatible = True
    try:
        context_compiler = ContextCompiler(ROOT, compiled)
        for role_id, tier, produces in (
            ("requirements_analyst", "standard", ["requirements_readiness", "sources_of_record"]),
            ("intake_analyst", "economy", ["qa_intake"]),
            ("adversarial_verifier", "high_reasoning", ["verifier_result"]),
        ):
            request = context_compiler.compile(role_id=role_id, task="preflight", workflow_context={"workflow_id": WORKFLOW_ID}, inputs={}, tier=tier, produces=produces, authorization_context={"actions_permitted": False}, attempt=1)
            make_openai_structured_output_schema(request.output_contract)
    except Exception as exc:
        structured_output_compatible = False
        errors.append(f"structured output incompatible: {exc}")
    estimator_available = input_estimator_available()
    if not estimator_available:
        errors.append("tiktoken estimator is unavailable")
    workflow = compiled.workflows[WORKFLOW_ID]
    actions = [action for node in workflow["nodes"] for action in node.get("actions", ()) if not action["capability"].startswith("artifacts.")]
    if actions:
        errors.append("workflow contains outward actions")
    flag_enabled = env.get(AUTHORIZATION_ENV) == AUTHORIZED_VALUE
    if run_requested and not flag_enabled:
        execution_errors.append(f"real campaign requires {AUTHORIZATION_ENV}={AUTHORIZED_VALUE}")
    if run_requested and campaign_db_path is None:
        execution_errors.append("real campaign requires an explicit persistent --campaign-db path")
    spend_authorization = None
    try:
        raw_spend = env.get(SPEND_AUTHORIZATION_ENV, "")
        spend_authorization = float(raw_spend)
        if not math.isfinite(spend_authorization) or spend_authorization < 0:
            raise ValueError
    except (TypeError, ValueError):
        # A non-finite or malformed value must never survive as an authorization,
        # whatever the mode; an absent value is an error only for execution requests.
        spend_authorization = None
        if run_requested or env.get(SPEND_AUTHORIZATION_ENV):
            execution_errors.append(f"real campaign requires finite non-negative {SPEND_AUTHORIZATION_ENV}")
    if ceiling is not None and spend_authorization is not None and ceiling > spend_authorization:
        execution_errors.append("derived conservative campaign ceiling exceeds authorized campaign spend")
    if recovery_authorization is not None and ceiling is not None:
        derived_recovery = ceiling + per_call.get(RECOVERY_MODEL, math.inf)
        if not math.isclose(derived_recovery, recovery_authorization.revised_conservative_exposure, rel_tol=0, abs_tol=1e-9):
            execution_errors.append("configured pricing does not reproduce the authorized recovery exposure")
        if spend_authorization is None or recovery_authorization.revised_conservative_exposure > spend_authorization:
            execution_errors.append("recovery conservative exposure exceeds authorized campaign spend")
    if run_requested and not env.get(provider["api_key_env"]):
        execution_errors.append("real campaign credentials are unavailable in the provider API key environment variable; credentials do not grant execution authorization")
    campaign_state, campaign_state_errors = _existing_campaign_state(campaign_db_path, spend_authorization, recovery_authorization)
    execution_errors.extend(campaign_state_errors)
    execution_authorized = run_requested and not preflight_only and flag_enabled and not errors and not execution_errors
    return {
        "workflow_id": WORKFLOW_ID,
        "execution_authorized": execution_authorized,
        "authorization_flag_configured": flag_enabled,
        "authorization_flag_env": AUTHORIZATION_ENV,
        "preflight_only": preflight_only,
        "campaign_db_configured": campaign_db_path is not None,
        "campaign_db_path": str(campaign_db_path) if campaign_db_path is not None else None,
        "pilot_case_ids": list(PILOT_CASES),
        "expansion_case_ids": list(EXPANSION_CASES),
        "expansion_authorized": False,
        "maximum_provider_calls": CAMPAIGN_MAX_CALLS,
        "recovery_maximum_provider_calls": RECOVERY_TOTAL_LIMIT if recovery_authorization is not None else None,
        "maximum_calls_by_cost_maximizing_legal_model_mix": mix.as_dict() if ceiling is not None else None,
        "legal_call_mix_options": [item.as_dict() for item in legal_campaign_call_mixes()],
        "maximum_individual_calls_by_model_across_legal_paths": {EXPECTED_MODELS["economy"]: 4, EXPECTED_MODELS["standard"]: 10, EXPECTED_MODELS["high_reasoning"]: 16},
        "recovery_maximum_sol_calls": RECOVERY_SOL_LIMIT if recovery_authorization is not None else None,
        "recovery_conservative_campaign_exposure": RECOVERY_CAMPAIGN_EXPOSURE if recovery_authorization is not None else None,
        "legal_paths": {"arm_a_per_case": {"adversarial_verifier_high_reasoning": 2}, "arm_b_per_case": {"intake_economy_standard": 3, "adversarial_verifier_high_reasoning": 2}, "natural_run": {"requirements_standard_high_reasoning": 3, "intake_economy_standard": 3, "adversarial_verifier_high_reasoning": 2}},
        "per_call_conservative_cost": per_call,
        "conservative_campaign_cost_ceiling": ceiling,
        "derived_conservative_ceiling": ceiling,
        "authorized_spend_ceiling": spend_authorization,
        **campaign_state,
        "maximum_compiled_input_tokens_per_request": max_input,
        "maximum_output_tokens_per_request": max_output,
        "conservative_cost_assumption": "all input charged at the maximum configured normal, cached-read, or cache-write input rate; no cached-read discount",
        "provider_tools": [],
        "outward_actions": actions,
        "store": False,
        "temporary_run_storage": True,
        "sanitized_bounded_reporting": True,
        "stops_at_gate": "qa_signoff",
        "pricing_configured": pricing is not None and ceiling is not None,
        "pricing_models": sorted(pricing) if isinstance(pricing, dict) else [],
        "input_estimator_available": estimator_available,
        "structured_output_compatible": structured_output_compatible,
        "configured_service_tier": configured_service_tier,
        "effective_service_tier": effective_service_tier,
        "standard_pricing_guaranteed": standard_pricing_guaranteed,
        "safety_errors": errors,
        "execution_errors": execution_errors,
        "safety_budgets_enforced": not errors,
    }


class CampaignBudgetExceeded(RuntimeError):
    pass


class CampaignScopeRefusal(CampaignBudgetExceeded):
    """A provider attempt outside the fixed attempt plan (not a flag, spend or authorization failure)."""


class RepairOutOfScope(CampaignScopeRefusal):
    """A runtime-issued repair attempt that the campaign plan does not allow.

    Raised before any reservation or dispatch, so no call is made and no quota is used.
    """

    def __init__(self, message: str, *, role_id: str, tier: str, attempt: int):
        super().__init__(message)
        self.role_id = role_id
        self.tier = tier
        self.attempt = attempt


RECOVERY_SCHEMA_SQL = """
CREATE TABLE campaign_reconciliations(
  reconciliation_id TEXT PRIMARY KEY,
  original_reservation_key TEXT NOT NULL UNIQUE,
  decision_type TEXT NOT NULL CHECK(decision_type='ABANDONED_UNKNOWN_COST'),
  reason TEXT NOT NULL,
  evidence_summary TEXT NOT NULL,
  blinded_input_hash TEXT NOT NULL,
  rubric_hash TEXT NOT NULL,
  approval_reference TEXT NOT NULL,
  human_actor TEXT NOT NULL,
  decision_timestamp TEXT NOT NULL,
  cost_treatment TEXT NOT NULL CHECK(cost_treatment='CONSERVATIVE_MAXIMUM'),
  conservative_cost_amount REAL NOT NULL,
  total_call_quota_consumed INTEGER NOT NULL CHECK(total_call_quota_consumed=1),
  model_quota_consumed INTEGER NOT NULL CHECK(model_quota_consumed=1),
  replacement_authorized INTEGER NOT NULL CHECK(replacement_authorized=1),
  permitted_replacement_count INTEGER NOT NULL CHECK(permitted_replacement_count=1),
  original_total_limit INTEGER NOT NULL,
  original_model_limit INTEGER NOT NULL,
  revised_total_limit INTEGER NOT NULL,
  revised_model_limit INTEGER NOT NULL,
  revised_conservative_exposure REAL NOT NULL,
  human_spend_ceiling REAL NOT NULL,
  FOREIGN KEY(original_reservation_key) REFERENCES call_reservations(reservation_key)
);
CREATE TABLE campaign_replacement_links(
  replacement_reservation_key TEXT PRIMARY KEY,
  reconciliation_id TEXT NOT NULL UNIQUE,
  original_reservation_key TEXT NOT NULL UNIQUE,
  created_timestamp TEXT NOT NULL,
  FOREIGN KEY(reconciliation_id) REFERENCES campaign_reconciliations(reconciliation_id),
  FOREIGN KEY(original_reservation_key) REFERENCES call_reservations(reservation_key),
  FOREIGN KEY(replacement_reservation_key) REFERENCES call_reservations(reservation_key)
);
CREATE TABLE campaign_schema_migrations(
  migration_id TEXT PRIMARY KEY,
  applied_timestamp TEXT NOT NULL,
  approval_reference TEXT NOT NULL,
  human_actor TEXT NOT NULL
);
CREATE TRIGGER campaign_reconciliations_no_update BEFORE UPDATE ON campaign_reconciliations BEGIN SELECT RAISE(ABORT,'reconciliation records are append-only'); END;
CREATE TRIGGER campaign_reconciliations_no_delete BEFORE DELETE ON campaign_reconciliations BEGIN SELECT RAISE(ABORT,'reconciliation records are append-only'); END;
CREATE TRIGGER campaign_replacement_links_no_update BEFORE UPDATE ON campaign_replacement_links BEGIN SELECT RAISE(ABORT,'replacement links are append-only'); END;
CREATE TRIGGER campaign_replacement_links_no_delete BEFORE DELETE ON campaign_replacement_links BEGIN SELECT RAISE(ABORT,'replacement links are append-only'); END;
CREATE TRIGGER campaign_schema_migrations_no_update BEFORE UPDATE ON campaign_schema_migrations BEGIN SELECT RAISE(ABORT,'migration records are append-only'); END;
CREATE TRIGGER campaign_schema_migrations_no_delete BEFORE DELETE ON campaign_schema_migrations BEGIN SELECT RAISE(ABORT,'migration records are append-only'); END;
CREATE TRIGGER reconciled_reservation_no_update BEFORE UPDATE ON call_reservations WHEN EXISTS(SELECT 1 FROM campaign_reconciliations WHERE original_reservation_key=OLD.reservation_key) BEGIN SELECT RAISE(ABORT,'reconciled dispatched reservation is immutable'); END;
CREATE TRIGGER reconciled_reservation_no_delete BEFORE DELETE ON call_reservations WHEN EXISTS(SELECT 1 FROM campaign_reconciliations WHERE original_reservation_key=OLD.reservation_key) BEGIN SELECT RAISE(ABORT,'reconciled dispatched reservation is immutable'); END;
"""
RECOVERY_TABLES = {"campaign_reconciliations", "campaign_replacement_links", "campaign_schema_migrations"}
RECOVERY_TRIGGERS = {"campaign_reconciliations_no_update", "campaign_reconciliations_no_delete", "campaign_replacement_links_no_update", "campaign_replacement_links_no_delete", "campaign_schema_migrations_no_update", "campaign_schema_migrations_no_delete", "reconciled_reservation_no_update", "reconciled_reservation_no_delete"}
RECOVERY_V1_COLUMNS = {
    "campaign_reconciliations": {"reconciliation_id", "original_reservation_key", "decision_type", "reason", "evidence_summary", "blinded_input_hash", "rubric_hash", "approval_reference", "human_actor", "decision_timestamp", "cost_treatment", "conservative_cost_amount", "total_call_quota_consumed", "model_quota_consumed", "replacement_authorized", "permitted_replacement_count", "original_total_limit", "original_model_limit", "revised_total_limit", "revised_model_limit", "revised_conservative_exposure", "human_spend_ceiling"},
    "campaign_replacement_links": {"replacement_reservation_key", "reconciliation_id", "original_reservation_key", "created_timestamp"},
    "campaign_schema_migrations": {"migration_id", "applied_timestamp", "approval_reference", "human_actor"},
}
RECOVERY_LIMIT_COLUMNS = {
    "original_terra_limit": "INTEGER NOT NULL CHECK(original_terra_limit=10)",
    "original_luna_limit": "INTEGER NOT NULL CHECK(original_luna_limit=4)",
    "original_conservative_campaign_maximum": "REAL NOT NULL CHECK(original_conservative_campaign_maximum=5.0847488)",
    "revised_terra_limit": "INTEGER NOT NULL CHECK(revised_terra_limit=10)",
    "revised_luna_limit": "INTEGER NOT NULL CHECK(revised_luna_limit=4)",
}
RECOVERY_V2_COLUMNS = {**RECOVERY_V1_COLUMNS, "campaign_reconciliations": RECOVERY_V1_COLUMNS["campaign_reconciliations"] | set(RECOVERY_LIMIT_COLUMNS)}

RECOVERY_AUTHORIZATION_SCHEMA_SQL = """
CREATE TABLE recovery_execution_authorizations(
  authorization_id TEXT NOT NULL PRIMARY KEY,
  authorization_json TEXT NOT NULL,
  payload_hash TEXT NOT NULL UNIQUE,
  issued_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  reconciliation_id TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  FOREIGN KEY(reconciliation_id) REFERENCES campaign_reconciliations(reconciliation_id)
);
CREATE TABLE recovery_authorization_events(
  event_id INTEGER PRIMARY KEY AUTOINCREMENT,
  authorization_id TEXT NOT NULL,
  event_type TEXT NOT NULL CHECK(event_type IN ('CONSUMED','REVOKED','REPAIR_GRANTED','REPAIR_CONSUMED')),
  occurred_at TEXT NOT NULL,
  actor TEXT NOT NULL,
  reference_or_reason TEXT NOT NULL,
  reservation_key TEXT,
  source_reservation_key TEXT,
  repair_identity TEXT,
  FOREIGN KEY(authorization_id) REFERENCES recovery_execution_authorizations(authorization_id)
);
CREATE UNIQUE INDEX recovery_authorization_consumed_once ON recovery_authorization_events(authorization_id) WHERE event_type='CONSUMED';
CREATE UNIQUE INDEX recovery_authorization_revoked_once ON recovery_authorization_events(authorization_id) WHERE event_type='REVOKED';
CREATE UNIQUE INDEX recovery_authorization_repair_granted_once ON recovery_authorization_events(authorization_id) WHERE event_type='REPAIR_GRANTED';
CREATE UNIQUE INDEX recovery_authorization_repair_consumed_once ON recovery_authorization_events(authorization_id) WHERE event_type='REPAIR_CONSUMED';
CREATE UNIQUE INDEX recovery_authorization_reservation_once ON recovery_authorization_events(reservation_key) WHERE reservation_key IS NOT NULL;
CREATE TRIGGER recovery_execution_authorizations_no_update BEFORE UPDATE ON recovery_execution_authorizations BEGIN SELECT RAISE(ABORT,'recovery execution authorizations are append-only'); END;
CREATE TRIGGER recovery_execution_authorizations_no_delete BEFORE DELETE ON recovery_execution_authorizations BEGIN SELECT RAISE(ABORT,'recovery execution authorizations are append-only'); END;
CREATE TRIGGER recovery_authorization_events_no_update BEFORE UPDATE ON recovery_authorization_events BEGIN SELECT RAISE(ABORT,'recovery authorization events are append-only'); END;
CREATE TRIGGER recovery_authorization_events_no_delete BEFORE DELETE ON recovery_authorization_events BEGIN SELECT RAISE(ABORT,'recovery authorization events are append-only'); END;
"""
RECOVERY_AUTHORIZATION_TABLES = {"recovery_execution_authorizations", "recovery_authorization_events"}
RECOVERY_AUTHORIZATION_TRIGGERS = {"recovery_execution_authorizations_no_update", "recovery_execution_authorizations_no_delete", "recovery_authorization_events_no_update", "recovery_authorization_events_no_delete"}
RECOVERY_AUTHORIZATION_INDEXES = {"recovery_authorization_consumed_once", "recovery_authorization_revoked_once", "recovery_authorization_repair_granted_once", "recovery_authorization_repair_consumed_once", "recovery_authorization_reservation_once"}
RECOVERY_AUTHORIZATION_COLUMNS = {
    "recovery_execution_authorizations": {"authorization_id", "authorization_json", "payload_hash", "issued_at", "expires_at", "reconciliation_id", "recorded_at"},
    "recovery_authorization_events": {"event_id", "authorization_id", "event_type", "occurred_at", "actor", "reference_or_reason", "reservation_key", "source_reservation_key", "repair_identity"},
}


def _recovery_schema_valid(connection: sqlite3.Connection, *, require_limits_v2: bool = False) -> bool:
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not RECOVERY_TABLES.issubset(tables):
        return False
    expected_columns = RECOVERY_V2_COLUMNS if require_limits_v2 else RECOVERY_V1_COLUMNS
    for table, expected in expected_columns.items():
        info = {row[1]: row for row in connection.execute(f"PRAGMA table_info({table})")}
        actual = set(info)
        if (actual != expected if require_limits_v2 else not expected.issubset(actual)):
            return False
        if require_limits_v2 and table == "campaign_reconciliations":
            table_sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0].upper()
            for name, definition in RECOVERY_LIMIT_COLUMNS.items():
                if str(info[name][2]).upper() != definition.split()[0] or info[name][3] != 1 or f"{name} {definition}".upper() not in table_sql:
                    return False
    triggers = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    return RECOVERY_TRIGGERS.issubset(triggers)


def recovery_migration_plan(path: Path) -> dict[str, Any]:
    """Inspect the production schema read-only; never creates or alters the database."""
    target = Path(path)
    if not target.exists():
        return {"status": "REFUSED", "reason": "campaign database does not exist", "would_modify": False}
    connection = sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"campaign_runs", "call_reservations"}.issubset(tables):
            return {"status": "REFUSED", "reason": "base campaign schema is incomplete", "would_modify": False}
        present = tables & RECOVERY_TABLES
        if present and present != RECOVERY_TABLES:
            return {"status": "REFUSED", "reason": "partial recovery migration state", "would_modify": False}
        if present == RECOVERY_TABLES:
            marker = connection.execute("SELECT 1 FROM campaign_schema_migrations WHERE migration_id=?", (RECOVERY_MIGRATION_ID,)).fetchone()
            valid = marker is not None and _recovery_schema_valid(connection)
            return {"status": "ALREADY_APPLIED" if valid else "REFUSED", "reason": None if valid else "recovery schema, triggers, or migration marker conflict", "would_modify": False}
        return {"status": "READY", "migration_id": RECOVERY_MIGRATION_ID, "preserved_rows": {"campaign_runs": connection.execute("SELECT COUNT(*) FROM campaign_runs").fetchone()[0], "call_reservations": connection.execute("SELECT COUNT(*) FROM call_reservations").fetchone()[0]}, "would_modify": True}
    finally:
        connection.close()


def apply_recovery_migration(path: Path, *, approval_reference: str, human_actor: str) -> None:
    """Apply only the reviewed additive schema; caller must hold separate human approval."""
    if not approval_reference.strip() or not human_actor.strip():
        raise CampaignBudgetExceeded("recovery migration requires explicit human approval and actor")
    plan = recovery_migration_plan(path)
    if plan.get("status") != "READY":
        raise CampaignBudgetExceeded(f"recovery migration refused: {plan.get('reason') or plan.get('status')}")
    connection = sqlite3.connect(Path(path))
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables & RECOVERY_TABLES:
            raise CampaignBudgetExceeded("recovery migration state changed after dry-run")
        # executescript commits implicitly, so execute the reviewed statements in
        # one explicit script transaction and quote only locally supplied audit text.
        connection.rollback()
        timestamp = datetime.now(timezone.utc).isoformat().replace("'", "''")
        approval = approval_reference.replace("'", "''")
        actor = human_actor.replace("'", "''")
        connection.executescript("BEGIN IMMEDIATE;\n" + RECOVERY_SCHEMA_SQL + f"\nINSERT INTO campaign_schema_migrations(migration_id,applied_timestamp,approval_reference,human_actor) VALUES('{RECOVERY_MIGRATION_ID}','{timestamp}','{approval}','{actor}');\nCOMMIT;")
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def recovery_limits_migration_plan(path: Path) -> dict[str, Any]:
    target = Path(path)
    if not target.exists():
        return {"status": "REFUSED", "reason": "campaign database does not exist", "would_modify": False}
    connection = sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        if not _recovery_schema_valid(connection):
            return {"status": "REFUSED", "reason": "exact reconciliation-v1 prerequisite schema is absent or conflicting", "would_modify": False}
        if connection.execute("SELECT 1 FROM campaign_schema_migrations WHERE migration_id=?", (RECOVERY_MIGRATION_ID,)).fetchone() is None:
            return {"status": "REFUSED", "reason": "reconciliation-v1 migration marker is absent", "would_modify": False}
        actual = {row[1]: str(row[2]).upper() for row in connection.execute("PRAGMA table_info(campaign_reconciliations)")}
        present = set(actual) & set(RECOVERY_LIMIT_COLUMNS)
        v2_marker = connection.execute("SELECT 1 FROM campaign_schema_migrations WHERE migration_id=?", (RECOVERY_LIMITS_MIGRATION_ID,)).fetchone()
        if present:
            if present != set(RECOVERY_LIMIT_COLUMNS) or v2_marker is None or not _recovery_schema_valid(connection, require_limits_v2=True):
                return {"status": "REFUSED", "reason": "partial or conflicting reconciliation-limits-v2 schema", "would_modify": False}
            return {"status": "ALREADY_APPLIED", "migration_id": RECOVERY_LIMITS_MIGRATION_ID, "would_modify": False}
        if v2_marker is not None:
            return {"status": "REFUSED", "reason": "limits-v2 marker exists without its columns", "would_modify": False}
        for table, expected in RECOVERY_V1_COLUMNS.items():
            if {row[1] for row in connection.execute(f"PRAGMA table_info({table})")} != expected:
                return {"status": "REFUSED", "reason": "reconciliation-v1 prerequisite schema contains unexpected columns", "would_modify": False}
        triggers = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        if triggers != RECOVERY_TRIGGERS:
            return {"status": "REFUSED", "reason": "reconciliation-v1 prerequisite trigger set is not exact", "would_modify": False}
        if connection.execute("SELECT COUNT(*) FROM campaign_reconciliations").fetchone()[0] != 0:
            return {"status": "REFUSED", "reason": "limits-v2 requires zero existing reconciliation rows", "would_modify": False}
        return {
            "status": "READY", "migration_id": RECOVERY_LIMITS_MIGRATION_ID, "would_modify": True,
            "columns_to_add": list(RECOVERY_LIMIT_COLUMNS),
            "preserved_rows": {"campaign_runs": connection.execute("SELECT COUNT(*) FROM campaign_runs").fetchone()[0], "call_reservations": connection.execute("SELECT COUNT(*) FROM call_reservations").fetchone()[0], "campaign_reconciliations": 0, "campaign_replacement_links": connection.execute("SELECT COUNT(*) FROM campaign_replacement_links").fetchone()[0]},
        }
    finally:
        connection.close()


def apply_recovery_limits_migration(path: Path, *, approval_reference: str, human_actor: str) -> None:
    if not approval_reference.strip() or not human_actor.strip():
        raise CampaignBudgetExceeded("limits-v2 migration requires explicit human approval and actor")
    plan = recovery_limits_migration_plan(path)
    if plan.get("status") != "READY":
        raise CampaignBudgetExceeded(f"limits-v2 migration refused: {plan.get('reason') or plan.get('status')}")
    timestamp = datetime.now(timezone.utc).isoformat().replace("'", "''")
    approval = approval_reference.replace("'", "''")
    actor = human_actor.replace("'", "''")
    statements = "\n".join(f"ALTER TABLE campaign_reconciliations ADD COLUMN {name} {definition};" for name, definition in RECOVERY_LIMIT_COLUMNS.items())
    connection = sqlite3.connect(Path(path))
    try:
        connection.executescript(
            "BEGIN IMMEDIATE;\n" + statements
            + f"\nINSERT INTO campaign_schema_migrations(migration_id,applied_timestamp,approval_reference,human_actor) VALUES('{RECOVERY_LIMITS_MIGRATION_ID}','{timestamp}','{approval}','{actor}');\nCOMMIT;"
        )
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _recovery_authorization_schema_valid(connection: sqlite3.Connection) -> bool:
    def normalized(sql: str | None) -> str:
        return "".join((sql or "").upper().split())

    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not RECOVERY_AUTHORIZATION_TABLES.issubset(tables):
        return False
    for table, expected in RECOVERY_AUTHORIZATION_COLUMNS.items():
        info = {row[1]: row for row in connection.execute(f"PRAGMA table_info({table})")}
        if set(info) != expected:
            return False
    auth_info = {row[1]: row for row in connection.execute("PRAGMA table_info(recovery_execution_authorizations)")}
    event_info = {row[1]: row for row in connection.execute("PRAGMA table_info(recovery_authorization_events)")}
    if any(str(auth_info[name][2]).upper() != "TEXT" for name in RECOVERY_AUTHORIZATION_COLUMNS["recovery_execution_authorizations"]):
        return False
    if auth_info["authorization_id"][3] != 1 or auth_info["authorization_id"][5] != 1:
        return False
    if any(auth_info[name][3] != 1 for name in RECOVERY_AUTHORIZATION_COLUMNS["recovery_execution_authorizations"] - {"authorization_id"}):
        return False
    if str(event_info["event_id"][2]).upper() != "INTEGER" or event_info["event_id"][5] != 1:
        return False
    if any(str(event_info[name][2]).upper() != "TEXT" or event_info[name][3] != 1 for name in {"authorization_id", "event_type", "occurred_at", "actor", "reference_or_reason"}):
        return False
    auth_fks = {(row[3], row[2], row[4]) for row in connection.execute("PRAGMA foreign_key_list(recovery_execution_authorizations)")}
    event_fks = {(row[3], row[2], row[4]) for row in connection.execute("PRAGMA foreign_key_list(recovery_authorization_events)")}
    if auth_fks != {("reconciliation_id", "campaign_reconciliations", "reconciliation_id")} or event_fks != {("authorization_id", "recovery_execution_authorizations", "authorization_id")}:
        return False
    object_sql = {(row[0], row[1]): normalized(row[2]) for row in connection.execute("SELECT name,type,sql FROM sqlite_master WHERE type IN ('trigger','index')")}
    expected_indexes = {
        "recovery_authorization_consumed_once": "CREATE UNIQUE INDEX recovery_authorization_consumed_once ON recovery_authorization_events(authorization_id) WHERE event_type='CONSUMED'",
        "recovery_authorization_revoked_once": "CREATE UNIQUE INDEX recovery_authorization_revoked_once ON recovery_authorization_events(authorization_id) WHERE event_type='REVOKED'",
        "recovery_authorization_repair_granted_once": "CREATE UNIQUE INDEX recovery_authorization_repair_granted_once ON recovery_authorization_events(authorization_id) WHERE event_type='REPAIR_GRANTED'",
        "recovery_authorization_repair_consumed_once": "CREATE UNIQUE INDEX recovery_authorization_repair_consumed_once ON recovery_authorization_events(authorization_id) WHERE event_type='REPAIR_CONSUMED'",
        "recovery_authorization_reservation_once": "CREATE UNIQUE INDEX recovery_authorization_reservation_once ON recovery_authorization_events(reservation_key) WHERE reservation_key IS NOT NULL",
    }
    expected_triggers = {
        "recovery_execution_authorizations_no_update": "CREATE TRIGGER recovery_execution_authorizations_no_update BEFORE UPDATE ON recovery_execution_authorizations BEGIN SELECT RAISE(ABORT,'recovery execution authorizations are append-only'); END",
        "recovery_execution_authorizations_no_delete": "CREATE TRIGGER recovery_execution_authorizations_no_delete BEFORE DELETE ON recovery_execution_authorizations BEGIN SELECT RAISE(ABORT,'recovery execution authorizations are append-only'); END",
        "recovery_authorization_events_no_update": "CREATE TRIGGER recovery_authorization_events_no_update BEFORE UPDATE ON recovery_authorization_events BEGIN SELECT RAISE(ABORT,'recovery authorization events are append-only'); END",
        "recovery_authorization_events_no_delete": "CREATE TRIGGER recovery_authorization_events_no_delete BEFORE DELETE ON recovery_authorization_events BEGIN SELECT RAISE(ABORT,'recovery authorization events are append-only'); END",
    }
    if any(object_sql.get((name, "index")) != normalized(sql) for name, sql in expected_indexes.items()):
        return False
    if any(object_sql.get((name, "trigger")) != normalized(sql) for name, sql in expected_triggers.items()):
        return False
    event_sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='recovery_authorization_events'").fetchone()[0].upper()
    return all(value in event_sql for value in ("'CONSUMED'", "'REVOKED'", "'REPAIR_GRANTED'", "'REPAIR_CONSUMED'"))


def recovery_authorization_migration_plan(path: Path) -> dict[str, Any]:
    """Validate the additive authorization schema plan without modifying the DB."""
    target = Path(path)
    if not target.exists():
        return {"status": "REFUSED", "reason": "campaign database does not exist", "would_modify": False}
    connection = sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        if not _recovery_schema_valid(connection, require_limits_v2=True):
            return {"status": "REFUSED", "reason": "exact reconciliation-limits-v2 prerequisite schema is absent or conflicting", "would_modify": False}
        markers = {row[0] for row in connection.execute("SELECT migration_id FROM campaign_schema_migrations")}
        if not {RECOVERY_MIGRATION_ID, RECOVERY_LIMITS_MIGRATION_ID}.issubset(markers):
            return {"status": "REFUSED", "reason": "required recovery migration markers are absent", "would_modify": False}
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        present = tables & RECOVERY_AUTHORIZATION_TABLES
        marker = RECOVERY_AUTHORIZATION_MIGRATION_ID in markers
        if present or marker:
            valid = present == RECOVERY_AUTHORIZATION_TABLES and marker and _recovery_authorization_schema_valid(connection)
            return {"status": "ALREADY_APPLIED" if valid else "REFUSED", "reason": None if valid else "partial or conflicting recovery-authorization-v3 schema", "would_modify": False}
        preserved = {table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("campaign_runs", "call_reservations", "campaign_reconciliations", "campaign_replacement_links")}
        return {"status": "READY", "migration_id": RECOVERY_AUTHORIZATION_MIGRATION_ID, "preserved_rows": preserved, "would_modify": True}
    finally:
        connection.close()


def apply_recovery_authorization_migration(path: Path, *, approval_reference: str, human_actor: str) -> None:
    if not approval_reference.strip() or not human_actor.strip():
        raise CampaignBudgetExceeded("authorization-v3 migration requires explicit human approval and actor")
    plan = recovery_authorization_migration_plan(path)
    if plan.get("status") != "READY":
        raise CampaignBudgetExceeded(f"authorization-v3 migration refused: {plan.get('reason') or plan.get('status')}")
    timestamp = datetime.now(timezone.utc).isoformat().replace("'", "''")
    approval = approval_reference.replace("'", "''")
    actor = human_actor.replace("'", "''")
    connection = sqlite3.connect(Path(path))
    try:
        connection.executescript(
            "BEGIN IMMEDIATE;\n" + RECOVERY_AUTHORIZATION_SCHEMA_SQL
            + f"\nINSERT INTO campaign_schema_migrations(migration_id,applied_timestamp,approval_reference,human_actor) VALUES('{RECOVERY_AUTHORIZATION_MIGRATION_ID}','{timestamp}','{approval}','{actor}');\nCOMMIT;"
        )
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


GATE_DISPOSITION_SCHEMA_SQL = """
CREATE TABLE campaign_gate_dispositions(
  gate_id TEXT NOT NULL PRIMARY KEY,
  campaign_run_key TEXT NOT NULL,
  scenario TEXT NOT NULL,
  arm TEXT NOT NULL,
  workflow_state TEXT NOT NULL CHECK(workflow_state='AWAITING_HUMAN'),
  gate_name TEXT NOT NULL,
  gate_type TEXT NOT NULL,
  stored_gate_status TEXT NOT NULL CHECK(stored_gate_status='pending'),
  gate_evidence_hash TEXT NOT NULL,
  report_snapshot_hash TEXT NOT NULL,
  verifier_snapshot_hash TEXT NOT NULL,
  human_actor TEXT NOT NULL,
  decision TEXT NOT NULL CHECK(decision IN ('APPROVE','NEEDS_REWORK','REJECT')),
  rationale TEXT NOT NULL,
  decision_reference TEXT NOT NULL UNIQUE,
  decided_at TEXT NOT NULL,
  FOREIGN KEY(campaign_run_key) REFERENCES campaign_runs(run_key)
);
CREATE UNIQUE INDEX campaign_gate_dispositions_run ON campaign_gate_dispositions(campaign_run_key);
CREATE TRIGGER campaign_gate_dispositions_no_update BEFORE UPDATE ON campaign_gate_dispositions BEGIN SELECT RAISE(ABORT,'campaign gate dispositions are append-only'); END;
CREATE TRIGGER campaign_gate_dispositions_no_delete BEFORE DELETE ON campaign_gate_dispositions BEGIN SELECT RAISE(ABORT,'campaign gate dispositions are append-only'); END;
CREATE TRIGGER campaign_runs_report_json_immutable BEFORE UPDATE OF report_json ON campaign_runs WHEN OLD.report_json IS NOT NULL AND NEW.report_json IS NOT OLD.report_json BEGIN SELECT RAISE(ABORT,'completed campaign report snapshots are immutable'); END;
"""


def _canonical_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _gate_disposition_schema_valid(connection: sqlite3.Connection) -> bool:
    expected_columns = {
        "gate_id", "campaign_run_key", "scenario", "arm", "workflow_state", "gate_name", "gate_type",
        "stored_gate_status", "gate_evidence_hash", "report_snapshot_hash", "verifier_snapshot_hash",
        "human_actor", "decision", "rationale", "decision_reference", "decided_at",
    }
    info = {row[1]: row for row in connection.execute("PRAGMA table_info(campaign_gate_dispositions)")}
    if set(info) != expected_columns or info.get("gate_id", (None,) * 6)[2:6:3] != ("TEXT", 1):
        return False
    if any(str(info[name][2]).upper() != "TEXT" or info[name][3] != 1 for name in expected_columns):
        return False
    foreign_keys = {(row[3], row[2], row[4]) for row in connection.execute("PRAGMA foreign_key_list(campaign_gate_dispositions)")}
    if foreign_keys != {("campaign_run_key", "campaign_runs", "run_key")}:
        return False
    def normalized(sql: str | None) -> str:
        return " ".join((sql or "").lower().replace("\n", " ").split()).replace(" ;", ";")
    expected = {
        ("campaign_gate_dispositions_run", "index"): "CREATE UNIQUE INDEX campaign_gate_dispositions_run ON campaign_gate_dispositions(campaign_run_key)",
        ("campaign_gate_dispositions_no_update", "trigger"): "CREATE TRIGGER campaign_gate_dispositions_no_update BEFORE UPDATE ON campaign_gate_dispositions BEGIN SELECT RAISE(ABORT,'campaign gate dispositions are append-only'); END",
        ("campaign_gate_dispositions_no_delete", "trigger"): "CREATE TRIGGER campaign_gate_dispositions_no_delete BEFORE DELETE ON campaign_gate_dispositions BEGIN SELECT RAISE(ABORT,'campaign gate dispositions are append-only'); END",
        ("campaign_runs_report_json_immutable", "trigger"): "CREATE TRIGGER campaign_runs_report_json_immutable BEFORE UPDATE OF report_json ON campaign_runs WHEN OLD.report_json IS NOT NULL AND NEW.report_json IS NOT OLD.report_json BEGIN SELECT RAISE(ABORT,'completed campaign report snapshots are immutable'); END",
    }
    actual = {(row[0], row[1]): normalized(row[2]) for row in connection.execute("SELECT name,type,sql FROM sqlite_master WHERE type IN ('index','trigger')")}
    if any(actual.get(key) != normalized(sql) for key, sql in expected.items()):
        return False
    table_sql = normalized(connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='campaign_gate_dispositions'").fetchone()[0])
    required_table_sql = (
        "create table campaign_gate_dispositions( gate_id text not null primary key, campaign_run_key text not null, "
        "scenario text not null, arm text not null, workflow_state text not null check(workflow_state='awaiting_human'), "
        "gate_name text not null, gate_type text not null, stored_gate_status text not null check(stored_gate_status='pending'), "
        "gate_evidence_hash text not null, report_snapshot_hash text not null, verifier_snapshot_hash text not null, "
        "human_actor text not null, decision text not null check(decision in ('approve','needs_rework','reject')), "
        "rationale text not null, decision_reference text not null unique, decided_at text not null, "
        "foreign key(campaign_run_key) references campaign_runs(run_key) )"
    )
    return table_sql == required_table_sql


def gate_disposition_migration_plan(path: Path) -> dict[str, Any]:
    target = Path(path)
    if not target.exists():
        return {"status": "REFUSED", "reason": "campaign database does not exist", "would_modify": False}
    connection = sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        markers = {row[0] for row in connection.execute("SELECT migration_id FROM campaign_schema_migrations")} if "campaign_schema_migrations" in tables else set()
        if RECOVERY_AUTHORIZATION_MIGRATION_ID not in markers or not _recovery_authorization_schema_valid(connection):
            return {"status": "REFUSED", "reason": "validated recovery-authorization-v3 prerequisite is missing", "would_modify": False}
        present = "campaign_gate_dispositions" in tables
        marker = GATE_DISPOSITION_MIGRATION_ID in markers
        if present or marker:
            valid = present and marker and _gate_disposition_schema_valid(connection)
            return {"status": "ALREADY_APPLIED" if valid else "REFUSED", "reason": None if valid else "partial or conflicting campaign-gate-dispositions-v4 schema", "would_modify": False}
        preserved = {table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("campaign_runs", "call_reservations", "campaign_reconciliations", "campaign_replacement_links", "recovery_execution_authorizations", "recovery_authorization_events")}
        return {"status": "READY", "migration_id": GATE_DISPOSITION_MIGRATION_ID, "preserved_rows": preserved, "would_modify": True}
    finally:
        connection.close()


def apply_gate_disposition_migration(path: Path, *, approval_reference: str, human_actor: str) -> None:
    if not approval_reference.strip() or not human_actor.strip():
        raise CampaignBudgetExceeded("gate-disposition migration requires explicit human approval and actor")
    plan = gate_disposition_migration_plan(path)
    if plan.get("status") != "READY":
        raise CampaignBudgetExceeded(f"gate-disposition migration refused: {plan.get('reason') or plan.get('status')}")
    timestamp = datetime.now(timezone.utc).isoformat().replace("'", "''")
    approval = approval_reference.replace("'", "''")
    actor = human_actor.replace("'", "''")
    connection = sqlite3.connect(Path(path))
    try:
        connection.executescript(
            "BEGIN IMMEDIATE;\n" + GATE_DISPOSITION_SCHEMA_SQL
            + f"\nINSERT INTO campaign_schema_migrations(migration_id,applied_timestamp,approval_reference,human_actor) VALUES('{GATE_DISPOSITION_MIGRATION_ID}','{timestamp}','{approval}','{actor}');\nCOMMIT;"
        )
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


CAMPAIGN_DB_MISSING_MESSAGE = "campaign database not found: --campaign-db must point to an existing campaign database"
CAMPAIGN_DB_UNOPENABLE_MESSAGE = "campaign database could not be opened: --campaign-db exists but SQLite cannot open it read-write (check that it is a file, its permissions, and that it is not on a UNC/network path)"


class CampaignCoordinator:
    """Persistent call reservations kept outside temporary per-run databases."""

    def __init__(self, path: Path, *, must_exist: bool = False):
        self.path = Path(path)
        if must_exist:
            # mode=rw never creates a file, so a missing path (or missing parent directory) fails at open time, not via a racy exists() check.
            try:
                self.connection = sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True)
            except sqlite3.OperationalError:
                # a path that exists but cannot be opened (a directory, denied permissions, a UNC path) is not "not found"
                raise CampaignBudgetExceeded(CAMPAIGN_DB_UNOPENABLE_MESSAGE if self.path.exists() else CAMPAIGN_DB_MISSING_MESSAGE) from None
            if self.path.stat().st_size == 0:  # an empty file is not a campaign database; opening it read-write wrote nothing
                self.connection.close()
                raise CampaignBudgetExceeded(CAMPAIGN_DB_MISSING_MESSAGE)
            existing = True
        else:
            existing = self.path.exists() and self.path.stat().st_size > 0
            self.connection = sqlite3.connect(self.path)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        if existing:
            tables = {row[0] for row in self.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"campaign_runs", "call_reservations"}.issubset(tables):
                self.connection.close()
                raise CampaignBudgetExceeded("existing campaign database has an incomplete base schema")
            if not RECOVERY_TABLES.issubset(tables):
                self.connection.close()
                raise CampaignBudgetExceeded("existing campaign database requires separately authorized recovery migration")
            markers = {row[0] for row in self.connection.execute("SELECT migration_id FROM campaign_schema_migrations")}
            if not {RECOVERY_MIGRATION_ID, RECOVERY_LIMITS_MIGRATION_ID}.issubset(markers) or not _recovery_schema_valid(self.connection, require_limits_v2=True):
                self.connection.close()
                raise CampaignBudgetExceeded("existing campaign database requires separately authorized reconciliation-limits-v2 migration")
            return
        self.connection.executescript("""
        CREATE TABLE IF NOT EXISTS campaign_runs(
          run_key TEXT PRIMARY KEY, case_id TEXT NOT NULL, arm TEXT NOT NULL, run_kind TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'PENDING', report_json TEXT,
          UNIQUE(case_id, arm, run_kind)
        );
        CREATE TABLE IF NOT EXISTS call_reservations(
          reservation_key TEXT PRIMARY KEY, run_key TEXT NOT NULL, role_id TEXT NOT NULL,
          tier TEXT NOT NULL, attempt INTEGER NOT NULL, status TEXT NOT NULL, estimated_cost REAL,
          FOREIGN KEY(run_key) REFERENCES campaign_runs(run_key)
        );
        """)
        self.connection.executescript(RECOVERY_SCHEMA_SQL)
        self.connection.execute("INSERT INTO campaign_schema_migrations(migration_id,applied_timestamp,approval_reference,human_actor) VALUES(?,?,?,?)", (RECOVERY_MIGRATION_ID, datetime.now(timezone.utc).isoformat(), "fresh-database-bootstrap", "system"))
        for name, definition in RECOVERY_LIMIT_COLUMNS.items():
            self.connection.execute(f"ALTER TABLE campaign_reconciliations ADD COLUMN {name} {definition}")
        self.connection.execute("INSERT INTO campaign_schema_migrations(migration_id,applied_timestamp,approval_reference,human_actor) VALUES(?,?,?,?)", (RECOVERY_LIMITS_MIGRATION_ID, datetime.now(timezone.utc).isoformat(), "fresh-database-bootstrap", "system"))
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def _require_gate_disposition_schema(self) -> None:
        markers = {row[0] for row in self.connection.execute("SELECT migration_id FROM campaign_schema_migrations")}
        if GATE_DISPOSITION_MIGRATION_ID not in markers or not _gate_disposition_schema_valid(self.connection):
            raise CampaignBudgetExceeded("campaign database requires separately authorized gate-disposition-v4 migration")

    def gate_disposition_binding(self, run_key: str) -> dict[str, str]:
        row = self.connection.execute("SELECT run_key,case_id,arm,status,report_json FROM campaign_runs WHERE run_key=?", (run_key,)).fetchone()
        if row is None or row["status"] != "COMPLETED" or not row["report_json"]:
            raise CampaignBudgetExceeded("gate disposition requires a completed immutable campaign snapshot")
        raw = row["report_json"]
        try:
            report = json.loads(raw)
            result = report["result"]
            workflow = result["workflow"]
            gate = result["gate"]
            verifier = result["adversarial_verifier"]
            evidence = gate["evidence"]
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise CampaignBudgetExceeded("campaign snapshot lacks durable gate evidence") from exc
        binding = {
            "campaign_run_key": row["run_key"],
            "scenario": row["case_id"],
            "arm": row["arm"],
            "workflow_state": workflow.get("state"),
            "gate_id": gate.get("gate_id"),
            "gate_name": workflow.get("current_node"),
            "gate_type": gate.get("gate_type"),
            "stored_gate_status": gate.get("status"),
            "gate_evidence_hash": _canonical_hash(evidence),
            "report_snapshot_hash": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            "verifier_snapshot_hash": _canonical_hash(verifier),
        }
        if report.get("scenario") != row["case_id"] or report.get("unblinded_arm") != row["arm"]:
            raise CampaignBudgetExceeded("campaign snapshot identity conflicts with its run record")
        if any(not isinstance(value, str) or not value for value in binding.values()):
            raise CampaignBudgetExceeded("campaign snapshot has incomplete gate identity")
        if binding["workflow_state"] != "AWAITING_HUMAN" or binding["stored_gate_status"] != "pending":
            raise CampaignBudgetExceeded("campaign snapshot does not contain a pending human gate")
        return binding

    def record_gate_disposition(self, disposition: CampaignGateDisposition) -> None:
        disposition.validate()
        self._require_gate_disposition_schema()
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            expected = self.gate_disposition_binding(disposition.campaign_run_key)
            actual = {name: getattr(disposition, name) for name in expected}
            if actual != expected:
                raise CampaignBudgetExceeded("gate disposition does not match the immutable reviewed snapshot")
            self.connection.execute(
                """INSERT INTO campaign_gate_dispositions(
                gate_id,campaign_run_key,scenario,arm,workflow_state,gate_name,gate_type,stored_gate_status,
                gate_evidence_hash,report_snapshot_hash,verifier_snapshot_hash,human_actor,decision,rationale,
                decision_reference,decided_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    disposition.gate_id, disposition.campaign_run_key, disposition.scenario, disposition.arm,
                    disposition.workflow_state, disposition.gate_name, disposition.gate_type,
                    disposition.stored_gate_status, disposition.gate_evidence_hash,
                    disposition.report_snapshot_hash, disposition.verifier_snapshot_hash,
                    disposition.human_actor, disposition.decision, disposition.rationale,
                    disposition.decision_reference, disposition.decided_at,
                ),
            )
            self.connection.commit()
        except sqlite3.IntegrityError as exc:
            self.connection.rollback()
            raise CampaignBudgetExceeded("gate disposition is append-only and the gate or reference already has a final decision") from exc
        except Exception:
            self.connection.rollback()
            raise

    def effective_gate_state(self, run_key: str) -> dict[str, Any]:
        historical = self.gate_disposition_binding(run_key)
        tables = {row[0] for row in self.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        disposition = None
        if "campaign_gate_dispositions" in tables:
            rows = self.connection.execute("SELECT * FROM campaign_gate_dispositions WHERE campaign_run_key=?", (run_key,)).fetchall()
            if len(rows) > 1:
                raise CampaignBudgetExceeded("campaign run has conflicting gate dispositions")
            if rows:
                disposition = dict(rows[0])
                persisted_binding = {name: disposition[name] for name in historical}
                if persisted_binding != historical:
                    raise CampaignBudgetExceeded("stored gate disposition is stale or conflicts with the immutable campaign snapshot")
        effective = {
            None: "AWAITING_HUMAN",
            "APPROVE": "HUMAN_APPROVED",
            "NEEDS_REWORK": "REWORK_REQUIRED",
            "REJECT": "REJECTED",
        }[None if disposition is None else disposition["decision"]]
        return {
            "historical_snapshot": {
                "gate_id": historical["gate_id"], "gate_name": historical["gate_name"],
                "gate_type": historical["gate_type"], "gate_status": historical["stored_gate_status"],
                "workflow_state": historical["workflow_state"], "report_snapshot_hash": historical["report_snapshot_hash"],
            },
            "human_disposition": disposition,
            "effective_workflow_state": effective,
            "rework_execution_authorized": False,
            "provider_execution_authorized": False,
        }

    def register_run(self, *, run_key: str, case_id: str, arm: str, run_kind: str) -> None:
        if case_id not in PILOT_CASES:
            raise CampaignBudgetExceeded("case is outside the authorized three-case pilot")
        if run_kind not in {"paired", "natural"} or arm not in ({"A", "B"} if run_kind == "paired" else {"NATURAL"}):
            raise CampaignBudgetExceeded("invalid campaign run classification")
        if run_kind == "natural" and self.connection.execute("SELECT 1 FROM campaign_runs WHERE run_kind='natural'").fetchone():
            raise CampaignBudgetExceeded("only one natural run is permitted")
        self.connection.execute("INSERT INTO campaign_runs(run_key,case_id,arm,run_kind,status,report_json) VALUES(?,?,?,?,?,NULL)", (run_key, case_id, arm, run_kind, "PENDING"))
        self.connection.commit()

    def record_reconciliation(self, authorization: RecoveryAuthorization) -> None:
        authorization.validate()
        original = self.connection.execute(
            "SELECT r.*,c.case_id,c.arm FROM call_reservations r JOIN campaign_runs c ON c.run_key=r.run_key WHERE r.reservation_key=?",
            (authorization.original_reservation_key,),
        ).fetchone()
        if original is None or original["status"] != "DISPATCHED":
            raise CampaignBudgetExceeded("recovery applies only to the approved unresolved dispatched reservation")
        if (original["case_id"], original["arm"], original["role_id"], original["tier"]) != (authorization.scenario, authorization.arm, authorization.role, authorization.tier):
            raise CampaignBudgetExceeded("recovery authorization does not match the persisted attempt")
        try:
            self.connection.execute(
                """INSERT INTO campaign_reconciliations(
                reconciliation_id,original_reservation_key,decision_type,reason,evidence_summary,blinded_input_hash,rubric_hash,approval_reference,human_actor,decision_timestamp,
                cost_treatment,conservative_cost_amount,total_call_quota_consumed,model_quota_consumed,replacement_authorized,
                permitted_replacement_count,original_total_limit,original_model_limit,revised_total_limit,revised_model_limit,
                revised_conservative_exposure,human_spend_ceiling,original_terra_limit,original_luna_limit,
                original_conservative_campaign_maximum,revised_terra_limit,revised_luna_limit) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (authorization.reconciliation_id, authorization.original_reservation_key, authorization.decision_type, authorization.reason,
                 authorization.evidence_summary, authorization.blinded_input_hash, authorization.rubric_hash, authorization.approval_reference, authorization.human_actor, authorization.decision_timestamp,
                 authorization.cost_treatment, authorization.conservative_cost_amount, 1, 1, 1, authorization.permitted_replacement_count,
                 CAMPAIGN_MAX_CALLS, MODEL_CALL_CAPS[RECOVERY_TIER], authorization.revised_total_limit, authorization.revised_sol_limit,
                 authorization.revised_conservative_exposure, authorization.human_spend_ceiling, authorization.original_terra_limit,
                 authorization.original_luna_limit, authorization.original_conservative_campaign_maximum,
                 authorization.revised_terra_limit, authorization.revised_luna_limit),
            )
            self.connection.commit()
        except sqlite3.IntegrityError as exc:
            self.connection.rollback()
            raise CampaignBudgetExceeded("reconciliation is append-only and already exists or conflicts") from exc

    def _validated_reconciliation(self, authorization: RecoveryAuthorization) -> sqlite3.Row:
        authorization.validate()
        row = self.connection.execute("SELECT * FROM campaign_reconciliations WHERE reconciliation_id=? AND original_reservation_key=?", (authorization.reconciliation_id, authorization.original_reservation_key)).fetchone()
        if row is None:
            raise CampaignBudgetExceeded("replacement requires a persisted human reconciliation")
        checks = {
            "decision_type": authorization.decision_type, "approval_reference": authorization.approval_reference,
            "human_actor": authorization.human_actor, "decision_timestamp": authorization.decision_timestamp,
            "blinded_input_hash": authorization.blinded_input_hash, "rubric_hash": authorization.rubric_hash,
            "cost_treatment": authorization.cost_treatment, "conservative_cost_amount": authorization.conservative_cost_amount,
            "permitted_replacement_count": authorization.permitted_replacement_count, "revised_total_limit": authorization.revised_total_limit,
            "revised_model_limit": authorization.revised_sol_limit, "revised_conservative_exposure": authorization.revised_conservative_exposure,
            "human_spend_ceiling": authorization.human_spend_ceiling,
            "original_terra_limit": authorization.original_terra_limit, "original_luna_limit": authorization.original_luna_limit,
            "original_conservative_campaign_maximum": authorization.original_conservative_campaign_maximum,
            "revised_terra_limit": authorization.revised_terra_limit, "revised_luna_limit": authorization.revised_luna_limit,
        }
        if any(row[key] != value for key, value in checks.items()):
            raise CampaignBudgetExceeded("recovery authorization differs from the persisted human decision")
        original = self.connection.execute("SELECT status,estimated_cost FROM call_reservations WHERE reservation_key=?", (authorization.original_reservation_key,)).fetchone()
        if original is None or original["status"] != "DISPATCHED" or original["estimated_cost"] is not None:
            raise CampaignBudgetExceeded("original unresolved dispatch history was altered")
        return row

    def _require_authorization_schema(self) -> None:
        markers = {row[0] for row in self.connection.execute("SELECT migration_id FROM campaign_schema_migrations")}
        if RECOVERY_AUTHORIZATION_MIGRATION_ID not in markers or not _recovery_authorization_schema_valid(self.connection):
            raise CampaignBudgetExceeded("recovery execution requires the separately approved authorization-v3 migration")

    @staticmethod
    def _authorization_payload(authorization: RecoveryExecutionAuthorization) -> tuple[str, str]:
        encoded = json.dumps(authorization.__dict__, sort_keys=True, separators=(",", ":"))
        return encoded, hashlib.sha256(encoded.encode()).hexdigest()

    def _authorization_state(self, authorization: RecoveryExecutionAuthorization, now: datetime) -> str:
        row = self.connection.execute("SELECT authorization_json,payload_hash,expires_at FROM recovery_execution_authorizations WHERE authorization_id=?", (authorization.authorization_id,)).fetchone()
        if row is None:
            return "UNREGISTERED"
        encoded, digest = self._authorization_payload(authorization)
        if row["authorization_json"] != encoded or row["payload_hash"] != digest:
            raise CampaignBudgetExceeded("authorization_id is already bound to a different payload")
        events = {item[0] for item in self.connection.execute("SELECT event_type FROM recovery_authorization_events WHERE authorization_id=?", (authorization.authorization_id,))}
        if "REVOKED" in events:
            return "REVOKED"
        if "CONSUMED" in events:
            return "CONSUMED"
        if now >= RecoveryExecutionAuthorization._utc(row["expires_at"], "expires_at"):
            return "EXPIRED"
        return "ACTIVE"

    def register_execution_authorization(self, authorization: RecoveryExecutionAuthorization, reconciliation: RecoveryAuthorization, *, now: datetime) -> str:
        self._require_authorization_schema()
        authorization.validate(now=now)
        authorization.validate_binding(reconciliation)
        self._validated_reconciliation(reconciliation)
        encoded, digest = self._authorization_payload(authorization)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            existing = self.connection.execute("SELECT authorization_json,payload_hash FROM recovery_execution_authorizations WHERE authorization_id=?", (authorization.authorization_id,)).fetchone()
            if existing is None:
                self.connection.execute(
                    "INSERT INTO recovery_execution_authorizations(authorization_id,authorization_json,payload_hash,issued_at,expires_at,reconciliation_id,recorded_at) VALUES(?,?,?,?,?,?,?)",
                    (authorization.authorization_id, encoded, digest, authorization.issued_at, authorization.expires_at, authorization.reconciliation_id, now.isoformat()),
                )
            elif existing["authorization_json"] != encoded or existing["payload_hash"] != digest:
                raise CampaignBudgetExceeded("authorization_id is already bound to a different payload")
            state = self._authorization_state(authorization, now)
            if state != "ACTIVE":
                raise CampaignBudgetExceeded(f"recovery execution authorization is {state.lower()}")
            self.connection.commit()
            return state
        except Exception:
            self.connection.rollback()
            raise

    def require_active_execution_authorization(self, authorization: RecoveryExecutionAuthorization, *, now: datetime) -> None:
        self._require_authorization_schema()
        authorization.validate(now=now)
        state = self._authorization_state(authorization, now)
        if state != "ACTIVE":
            raise CampaignBudgetExceeded(f"recovery execution authorization is {state.lower()}")

    def execution_authorization_status(self, authorization: RecoveryExecutionAuthorization, *, now: datetime) -> str:
        self._require_authorization_schema()
        return self._authorization_state(authorization, now)

    def revoke_execution_authorization(self, authorization_id: str, *, actor: str, reference_or_reason: str, occurred_at: str, now: datetime | None = None) -> None:
        self._require_authorization_schema()
        if not authorization_id.strip() or not actor.strip() or not reference_or_reason.strip():
            raise CampaignBudgetExceeded("revocation requires authorization ID, actor, and reference or reason")
        timestamp = RecoveryExecutionAuthorization._utc(occurred_at, "revocation occurred_at")
        current = now or datetime.now(timezone.utc)
        if timestamp > current + RECOVERY_AUTHORIZATION_CLOCK_SKEW:
            raise CampaignBudgetExceeded("revocation timestamp is materially in the future")
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            row = self.connection.execute("SELECT authorization_json FROM recovery_execution_authorizations WHERE authorization_id=?", (authorization_id,)).fetchone()
            if row is None:
                raise CampaignBudgetExceeded("revocation authorization_id is unknown")
            authorization = RecoveryExecutionAuthorization(**json.loads(row["authorization_json"]))
            if timestamp < RecoveryExecutionAuthorization._utc(authorization.issued_at, "issued_at"):
                raise CampaignBudgetExceeded("revocation timestamp precedes authorization issuance")
            state = self._authorization_state(authorization, current)
            repair_granted = self.connection.execute("SELECT 1 FROM recovery_authorization_events WHERE authorization_id=? AND event_type='REPAIR_GRANTED'", (authorization_id,)).fetchone()
            repair_consumed = self.connection.execute("SELECT 1 FROM recovery_authorization_events WHERE authorization_id=? AND event_type='REPAIR_CONSUMED'", (authorization_id,)).fetchone()
            if state != "ACTIVE" and not (state == "CONSUMED" and repair_granted is not None and repair_consumed is None):
                raise CampaignBudgetExceeded("only an active authorization or its unused repair grant can be revoked")
            self.connection.execute("INSERT INTO recovery_authorization_events(authorization_id,event_type,occurred_at,actor,reference_or_reason) VALUES(?,?,?,?,?)", (authorization_id, "REVOKED", timestamp.isoformat(), actor, reference_or_reason))
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    def consume_and_dispatch(self, reservation_key: str, authorization: RecoveryExecutionAuthorization, *, now: datetime) -> None:
        self._require_authorization_schema()
        authorization.validate(now=now)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            if self._authorization_state(authorization, now) != "ACTIVE":
                raise CampaignBudgetExceeded("recovery execution authorization is not active")
            cursor = self.connection.execute("UPDATE call_reservations SET status='DISPATCHED' WHERE reservation_key=? AND status='RESERVED'", (reservation_key,))
            if cursor.rowcount != 1:
                raise CampaignBudgetExceeded("provider dispatch lacks an active reservation")
            self.connection.execute(
                "INSERT INTO recovery_authorization_events(authorization_id,event_type,occurred_at,actor,reference_or_reason,reservation_key) VALUES(?,?,?,?,?,?)",
                (authorization.authorization_id, "CONSUMED", now.isoformat(), authorization.human_actor, authorization.approval_reference, reservation_key),
            )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    def grant_repair(self, authorization: RecoveryExecutionAuthorization, *, source_reservation_key: str, repair_identity: str, reason: str, now: datetime) -> None:
        self._require_authorization_schema()
        authorization.validate(now=now)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            if self._authorization_state(authorization, now) != "CONSUMED":
                raise CampaignBudgetExceeded("repair grant requires a consumed replacement authorization")
            self.connection.execute(
                "INSERT INTO recovery_authorization_events(authorization_id,event_type,occurred_at,actor,reference_or_reason,source_reservation_key,repair_identity) VALUES(?,?,?,?,?,?,?)",
                (authorization.authorization_id, "REPAIR_GRANTED", now.isoformat(), "system", reason, source_reservation_key, repair_identity),
            )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    def consume_repair_and_dispatch(self, reservation_key: str, authorization: RecoveryExecutionAuthorization, *, repair_identity: str, now: datetime) -> None:
        self._require_authorization_schema()
        authorization.validate(now=now)
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            state = self._authorization_state(authorization, now)
            grant = self.connection.execute("SELECT 1 FROM recovery_authorization_events WHERE authorization_id=? AND event_type='REPAIR_GRANTED' AND repair_identity=?", (authorization.authorization_id, repair_identity)).fetchone()
            used = self.connection.execute("SELECT 1 FROM recovery_authorization_events WHERE authorization_id=? AND event_type='REPAIR_CONSUMED'", (authorization.authorization_id,)).fetchone()
            if state != "CONSUMED" or grant is None or used is not None:
                raise CampaignBudgetExceeded("repair dispatch lacks an unused result-bound repair grant")
            cursor = self.connection.execute("UPDATE call_reservations SET status='DISPATCHED' WHERE reservation_key=? AND status='RESERVED'", (reservation_key,))
            if cursor.rowcount != 1:
                raise CampaignBudgetExceeded("repair dispatch lacks an active reservation")
            self.connection.execute(
                "INSERT INTO recovery_authorization_events(authorization_id,event_type,occurred_at,actor,reference_or_reason,reservation_key,repair_identity) VALUES(?,?,?,?,?,?,?)",
                (authorization.authorization_id, "REPAIR_CONSUMED", now.isoformat(), "system", "runtime-issued repair", reservation_key, repair_identity),
            )
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    def resume_or_register(self, *, run_key: str, case_id: str, arm: str, run_kind: str, recovery_authorization: RecoveryAuthorization | None = None, execution_authorization: RecoveryExecutionAuthorization | None = None, now: datetime | None = None) -> tuple[str, dict[str, Any] | None]:
        existing = self.connection.execute("SELECT * FROM campaign_runs WHERE run_key=?", (run_key,)).fetchone()
        if existing is None:
            self.register_run(run_key=run_key, case_id=case_id, arm=arm, run_kind=run_kind)
            return "NEW", None
        if (existing["case_id"], existing["arm"], existing["run_kind"]) != (case_id, arm, run_kind):
            raise CampaignBudgetExceeded("campaign run key conflicts with existing accounting identity")
        if existing["status"] == "COMPLETED" and existing["report_json"]:
            return "COMPLETED", json.loads(existing["report_json"])
        # One writer at a time: the status read and the RESERVED sweep are a single atomic step.
        # BEGIN stays outside the try so a refused BEGIN never rolls back a caller's transaction.
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            reservations = self.connection.execute("SELECT reservation_key,status FROM call_reservations WHERE run_key=? AND status <> 'ROLLED_BACK'", (run_key,)).fetchall()
            statuses = {row["status"] for row in reservations}
            if "DISPATCHED" in statuses:
                if recovery_authorization is None:
                    raise CampaignBudgetExceeded("campaign run has an unresolved dispatched attempt; automatic paid retry is forbidden")
                self._validated_reconciliation(recovery_authorization)
                if not any(row["reservation_key"] == recovery_authorization.original_reservation_key for row in reservations):
                    raise CampaignBudgetExceeded("recovery authorization belongs to a different campaign run")
                links = self.connection.execute("SELECT replacement_reservation_key FROM campaign_replacement_links WHERE reconciliation_id=?", (recovery_authorization.reconciliation_id,)).fetchall()
                if links:
                    replacement = self.connection.execute("SELECT status FROM call_reservations WHERE reservation_key=?", (links[0]["replacement_reservation_key"],)).fetchone()
                    if replacement is not None and replacement["status"] == "RESERVED" and execution_authorization is not None:
                        self.require_active_execution_authorization(execution_authorization, now=now or datetime.now(timezone.utc))
                        return "RECOVERY", None
                    if replacement is None or replacement["status"] != "FINALIZED":
                        raise CampaignBudgetExceeded("linked replacement is not safely resumable")
                    raise CampaignBudgetExceeded("linked replacement finalized without a completed report; manual recovery is required")
                return "RECOVERY", None
            if "FINALIZED" in statuses:
                raise CampaignBudgetExceeded("campaign run has finalized paid attempts but no completed sanitized report; manual recovery is required")
            self.connection.execute("UPDATE call_reservations SET status='ROLLED_BACK' WHERE run_key=? AND status='RESERVED'", (run_key,))
            self.connection.commit()
            return "RETRYABLE", None
        finally:
            if self.connection.in_transaction:
                self.connection.rollback()

    def record_failure_snapshot(self, run_key: str, report: Mapping[str, Any]) -> None:
        """Store a failed run's sanitized evidence without completing the run.

        The run stays PENDING, so resume, replay refusal and gate rules are unchanged; only a run
        with no stored report can receive one, and an oversize snapshot is reduced to its classification.
        """
        encoded = json.dumps(report, sort_keys=True, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > PERSISTED_REPORT_LIMIT_BYTES:
            minimal = {**{key: report[key] for key in ("scenario", "unblinded_arm", "run_status", "failure") if key in report}, "result": None, "detail_truncated": True}
            encoded = json.dumps(minimal, sort_keys=True, separators=(",", ":"))
        cursor = self.connection.execute("UPDATE campaign_runs SET report_json=? WHERE run_key=? AND status='PENDING' AND report_json IS NULL", (encoded, run_key))
        if cursor.rowcount != 1:
            raise CampaignBudgetExceeded("failure snapshot does not match a pending run without a stored report")
        self.connection.commit()

    def complete_run(self, run_key: str, report: Mapping[str, Any]) -> None:
        encoded = json.dumps(report, sort_keys=True, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > PERSISTED_REPORT_LIMIT_BYTES:
            raise CampaignBudgetExceeded("sanitized campaign run report exceeds the persistent size limit")
        cursor = self.connection.execute("UPDATE campaign_runs SET status='COMPLETED',report_json=? WHERE run_key=? AND status='PENDING'", (encoded, run_key))
        if cursor.rowcount != 1:
            raise CampaignBudgetExceeded("campaign run completion does not match a pending accounting record")
        self.connection.commit()

    def reserve(self, *, run_key: str, role_id: str, tier: str, attempt: int, recovery_authorization: RecoveryAuthorization | None = None, execution_authorization: RecoveryExecutionAuthorization | None = None, now: datetime | None = None) -> str:
        # Assumption (documented): one process writes a campaign database at a time. The guard, key
        # allocation and INSERT below are nevertheless a single BEGIN IMMEDIATE transaction.
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            reservation_key = self._reserve_locked(run_key=run_key, role_id=role_id, tier=tier, attempt=attempt, recovery_authorization=recovery_authorization, execution_authorization=execution_authorization, now=now)
            self.connection.commit()
            return reservation_key
        except BaseException:
            if self.connection.in_transaction:
                self.connection.rollback()
            raise

    def _next_reservation_key(self, run_key: str, role_id: str, attempt: int, *, recovery: bool) -> str:
        """Deterministic key for a (run, role, attempt); retries after a ROLLED_BACK row get ':retry:{n}'.

        Exact-existence probes only (never LIKE: '_' is a wildcard). A recovery run never retries: a
        pre-existing key fails closed because recovery_scope_audit derives the repair key literally.
        """
        base = f"{run_key}:{role_id}:{attempt}"
        taken = lambda key: self.connection.execute("SELECT 1 FROM call_reservations WHERE reservation_key=?", (key,)).fetchone() is not None
        if not taken(base):
            return base
        if recovery:
            raise CampaignBudgetExceeded("recovery reservation key already exists; retry under recovery authorization is not supported and needs manual review")
        number = 1
        while taken(f"{base}:retry:{number}"):
            number += 1
        return f"{base}:retry:{number}"

    def _reserve_locked(self, *, run_key: str, role_id: str, tier: str, attempt: int, recovery_authorization: RecoveryAuthorization | None, execution_authorization: RecoveryExecutionAuthorization | None, now: datetime | None) -> str:
        run = self.connection.execute("SELECT * FROM campaign_runs WHERE run_key=?", (run_key,)).fetchone()
        if run is None:
            raise CampaignBudgetExceeded("campaign run is not registered")
        active = "status <> 'ROLLED_BACK'"
        total = self.connection.execute(f"SELECT COUNT(*) FROM call_reservations WHERE {active}").fetchone()[0]
        recovery = None
        if recovery_authorization is not None:
            recovery = self._validated_reconciliation(recovery_authorization)
        total_limit = recovery_authorization.revised_total_limit if recovery is not None else CAMPAIGN_MAX_CALLS
        model_limits = dict(MODEL_CALL_CAPS)
        if recovery is not None:
            model_limits[RECOVERY_TIER] = recovery_authorization.revised_sol_limit
        if total >= total_limit:
            raise CampaignBudgetExceeded("campaign-wide provider call ceiling reached")
        run_total = self.connection.execute(f"SELECT COUNT(*) FROM call_reservations WHERE run_key=? AND {active}", (run_key,)).fetchone()[0]
        role_total = self.connection.execute(f"SELECT COUNT(*) FROM call_reservations WHERE run_key=? AND role_id=? AND {active}", (run_key, role_id)).fetchone()[0]
        tier_total = self.connection.execute(f"SELECT COUNT(*) FROM call_reservations WHERE tier=? AND {active}", (tier,)).fetchone()[0]
        if tier not in model_limits or tier_total >= model_limits[tier]:
            raise CampaignBudgetExceeded("campaign-wide model call ceiling reached")
        caps = self._caps(dict(run))
        if recovery is not None and run_key == f"{recovery_authorization.scenario}:{recovery_authorization.arm}":
            caps = {"run": 3, "roles": {RECOVERY_ROLE: 3}, "allowed": {(RECOVERY_ROLE, RECOVERY_TIER)}}
        if (role_id, tier) not in caps["allowed"] or run_total >= caps["run"] or role_total >= caps["roles"].get(role_id, 0):
            raise CampaignBudgetExceeded("per-run or per-role provider call ceiling reached")
        if role_id == "intake_analyst":
            expected_tier = ("economy", "standard", "standard")[role_total]
            if tier != expected_tier:
                raise CampaignBudgetExceeded("Intake campaign path must be economy, then standard, then same-tier standard repair")
        replacement = recovery is not None and run_key == f"{recovery_authorization.scenario}:{recovery_authorization.arm}" and role_id == recovery_authorization.role and tier == recovery_authorization.tier and attempt == 1
        recovery_repair = recovery is not None and run_key == f"{recovery_authorization.scenario}:{recovery_authorization.arm}" and role_id == recovery_authorization.role and tier == recovery_authorization.tier and attempt == 2
        if recovery is not None and run_key == f"{recovery_authorization.scenario}:{recovery_authorization.arm}" and not replacement:
            link = self.connection.execute("SELECT replacement_reservation_key FROM campaign_replacement_links WHERE reconciliation_id=?", (recovery_authorization.reconciliation_id,)).fetchone()
            linked = self.connection.execute("SELECT status FROM call_reservations WHERE reservation_key=?", (link["replacement_reservation_key"],)).fetchone() if link is not None else None
            if not recovery_repair or linked is None or linked["status"] != "FINALIZED":
                raise CampaignBudgetExceeded("recovery exception permits only the linked replacement and its attempt-2 repair")
        if replacement:
            existing_link = self.connection.execute("SELECT replacement_reservation_key FROM campaign_replacement_links WHERE reconciliation_id=?", (recovery_authorization.reconciliation_id,)).fetchone()
            if existing_link is not None:
                existing = self.connection.execute("SELECT status FROM call_reservations WHERE reservation_key=?", (existing_link["replacement_reservation_key"],)).fetchone()
                if existing is not None and existing["status"] == "RESERVED" and execution_authorization is not None:
                    self.require_active_execution_authorization(execution_authorization, now=now or datetime.now(timezone.utc))
                    return existing_link["replacement_reservation_key"]
                raise CampaignBudgetExceeded("only one linked replacement is authorized")
            sequence = self.connection.execute("SELECT COUNT(*) FROM call_reservations WHERE reservation_key LIKE ?", (f"{recovery_authorization.original_reservation_key}:replacement:%",)).fetchone()[0] + 1
            reservation_key = f"{recovery_authorization.original_reservation_key}:replacement:{sequence}"
        else:
            if recovery is None and self.connection.execute(f"SELECT 1 FROM call_reservations WHERE run_key=? AND role_id=? AND attempt=? AND {active}", (run_key, role_id, attempt)).fetchone() is not None:
                raise CampaignBudgetExceeded("attempt already reserved or dispatched")
            reservation_key = self._next_reservation_key(run_key, role_id, attempt, recovery=recovery is not None)
        self.connection.execute("INSERT INTO call_reservations(reservation_key,run_key,role_id,tier,attempt,status,estimated_cost) VALUES(?,?,?,?,?,?,NULL)", (reservation_key, run_key, role_id, tier, attempt, "RESERVED"))
        return reservation_key

    def link_replacement(self, authorization: RecoveryAuthorization, replacement_reservation_key: str) -> None:
        self._validated_reconciliation(authorization)
        replacement = self.connection.execute("SELECT run_key,role_id,tier,status FROM call_reservations WHERE reservation_key=?", (replacement_reservation_key,)).fetchone()
        if replacement is None or (replacement["run_key"], replacement["role_id"], replacement["tier"], replacement["status"]) != (f"{authorization.scenario}:{authorization.arm}", authorization.role, authorization.tier, "RESERVED"):
            raise CampaignBudgetExceeded("replacement linkage requires the exact prepared reserved attempt")
        existing_link = self.connection.execute("SELECT replacement_reservation_key FROM campaign_replacement_links WHERE reconciliation_id=?", (authorization.reconciliation_id,)).fetchone()
        if existing_link is not None:
            if existing_link["replacement_reservation_key"] == replacement_reservation_key:
                return
            raise CampaignBudgetExceeded("only one linked replacement is authorized")
        try:
            self.connection.execute("INSERT INTO campaign_replacement_links(replacement_reservation_key,reconciliation_id,original_reservation_key,created_timestamp) VALUES(?,?,?,?)", (replacement_reservation_key, authorization.reconciliation_id, authorization.original_reservation_key, datetime.now(timezone.utc).isoformat()))
            self.connection.commit()
        except sqlite3.IntegrityError as exc:
            self.connection.rollback()
            raise CampaignBudgetExceeded("only one linked replacement is authorized") from exc

    def dispatched(self, reservation_key: str) -> None:
        cursor = self.connection.execute("UPDATE call_reservations SET status='DISPATCHED' WHERE reservation_key=? AND status='RESERVED'", (reservation_key,))
        if cursor.rowcount != 1:
            raise CampaignBudgetExceeded("provider dispatch lacks an active reservation")
        self.connection.commit()

    def rollback(self, reservation_key: str) -> None:
        self.connection.execute("UPDATE call_reservations SET status='ROLLED_BACK' WHERE reservation_key=? AND status='RESERVED'", (reservation_key,))
        self.connection.commit()

    def replacement_is_linked(self, reservation_key: str) -> bool:
        return self.connection.execute("SELECT 1 FROM campaign_replacement_links WHERE replacement_reservation_key=?", (reservation_key,)).fetchone() is not None

    def finalize(self, reservation_key: str, estimated_cost: float | None) -> None:
        if estimated_cost is not None and (not isinstance(estimated_cost, (int, float)) or isinstance(estimated_cost, bool) or not math.isfinite(estimated_cost) or estimated_cost < 0):
            raise CampaignBudgetExceeded("provider attempt reported invalid cost telemetry")
        cursor = self.connection.execute(
            "UPDATE call_reservations SET status='FINALIZED',estimated_cost=? WHERE reservation_key=? AND status='DISPATCHED'",
            (estimated_cost, reservation_key),
        )
        if cursor.rowcount != 1:
            raise CampaignBudgetExceeded("provider result lacks a dispatched campaign reservation")
        self.connection.commit()

    def counts(self) -> dict[str, Any]:
        rows = self.connection.execute("SELECT tier,COUNT(*) count FROM call_reservations WHERE status <> 'ROLLED_BACK' GROUP BY tier").fetchall()
        rolled_back = self.connection.execute("SELECT COUNT(*) FROM call_reservations WHERE status = 'ROLLED_BACK'").fetchone()[0]
        return {"total": sum(row["count"] for row in rows), "by_tier": {row["tier"]: row["count"] for row in rows}, "rolled_back_reservations": rolled_back}

    def cost_summary(self, authorized_spend: float | None) -> dict[str, Any]:
        active = self.connection.execute("SELECT status,estimated_cost FROM call_reservations WHERE status <> 'ROLLED_BACK'").fetchall()
        complete = all(row["status"] == "FINALIZED" and row["estimated_cost"] is not None for row in active)
        known_observed = sum(float(row["estimated_cost"]) for row in active if row["status"] == "FINALIZED" and row["estimated_cost"] is not None)
        observed = sum(float(row["estimated_cost"]) for row in active) if complete else (0.0 if not active else None)
        remaining = authorized_spend - observed if authorized_spend is not None and observed is not None else None
        reconciliation = self.connection.execute("SELECT conservative_cost_amount FROM campaign_reconciliations").fetchall()
        unresolved_exposure = sum(float(row["conservative_cost_amount"]) for row in reconciliation)
        return {"actual_observed_cost": observed, "known_observed_cost": known_observed, "observed_cost_complete": complete, "remaining_authorized_spend": remaining, "conservative_unresolved_exposure": unresolved_exposure, "known_cost_plus_conservative_unresolved_exposure": known_observed + unresolved_exposure}

    def recovery_summary(self) -> dict[str, Any]:
        rows = self.connection.execute("""SELECT r.*,l.replacement_reservation_key,c.status replacement_status,c.estimated_cost replacement_observed_cost,cr.status run_status
            FROM campaign_reconciliations r LEFT JOIN campaign_replacement_links l ON l.reconciliation_id=r.reconciliation_id
            LEFT JOIN call_reservations c ON c.reservation_key=l.replacement_reservation_key
            LEFT JOIN campaign_runs cr ON cr.run_key=c.run_key ORDER BY r.decision_timestamp""").fetchall()
        return {"reliability_incidents": [{"original_reservation_key": row["original_reservation_key"], "original_state": "DISPATCHED", "decision_type": row["decision_type"], "cost_treatment": row["cost_treatment"], "conservative_unknown_cost": row["conservative_cost_amount"], "replacement_reservation_key": row["replacement_reservation_key"], "replacement_status": row["replacement_status"], "replacement_observed_cost": row["replacement_observed_cost"], "model_quality_scored_from": row["replacement_reservation_key"] if row["replacement_status"] == "FINALIZED" and row["run_status"] == "COMPLETED" else None} for row in rows]}

    def recovery_scope_audit(self, authorization: RecoveryAuthorization) -> dict[str, Any]:
        """Report durable reservations outside one recovery approval without deleting them."""
        self._validated_reconciliation(authorization)
        link = self.connection.execute(
            "SELECT replacement_reservation_key FROM campaign_replacement_links WHERE reconciliation_id=?",
            (authorization.reconciliation_id,),
        ).fetchone()
        allowed = {authorization.original_reservation_key}
        if link is not None:
            allowed.add(link["replacement_reservation_key"])
        # A repair is authorized by durable facts, never by its outcome: a persisted grant derived from the
        # replacement's result and a matching consumption event for exactly this reservation, whether or
        # not the repaired response validated or a report was stored.
        repair_key = f"{authorization.scenario}:{authorization.arm}:{authorization.role}:2"
        tables = {row[0] for row in self.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if link is not None and RECOVERY_AUTHORIZATION_TABLES.issubset(tables):
            consumed = self.connection.execute(
                """SELECT c.reservation_key,c.repair_identity,c.authorization_id FROM recovery_authorization_events c
                JOIN recovery_execution_authorizations a ON a.authorization_id=c.authorization_id
                WHERE c.event_type='REPAIR_CONSUMED' AND a.reconciliation_id=? AND c.reservation_key=?""",
                (authorization.reconciliation_id, repair_key),
            ).fetchall()
            for event in consumed:
                grant = self.connection.execute(
                    "SELECT 1 FROM recovery_authorization_events WHERE authorization_id=? AND event_type='REPAIR_GRANTED' AND repair_identity=? AND source_reservation_key=?",
                    (event["authorization_id"], event["repair_identity"], link["replacement_reservation_key"]),
                ).fetchone()
                if grant is not None and event["repair_identity"] == f"{event['authorization_id']}:attempt:2":
                    allowed.add(repair_key)
        rows = self.connection.execute(
            "SELECT reservation_key,run_key,role_id,tier,attempt,status,estimated_cost FROM call_reservations WHERE status <> 'ROLLED_BACK' ORDER BY rowid"
        ).fetchall()
        violations = [
            {
                **dict(row),
                "classification": "UNAUTHORIZED_SCOPE_EXECUTION",
                "authorization_present": False,
                "included_in_reliability_telemetry": True,
                "included_in_exposure_and_cost_accounting": True,
                "eligible_for_controlled_comparison": False,
                "eligible_for_model_quality": False,
            }
            for row in rows
            if row["reservation_key"] not in allowed
        ]
        return {"execution_scope": "recovery_only", "out_of_scope_executions": violations}

    @staticmethod
    def _caps(run: Mapping[str, Any]) -> dict[str, Any]:
        if run["run_kind"] == "natural":
            return {"run": 8, "roles": {"requirements_analyst": 3, "intake_analyst": 3, "adversarial_verifier": 2}, "allowed": {("requirements_analyst", "standard"), ("requirements_analyst", "high_reasoning"), ("intake_analyst", "economy"), ("intake_analyst", "standard"), ("adversarial_verifier", "high_reasoning")}}
        if run["arm"] == "A":
            return {"run": 2, "roles": {"adversarial_verifier": 2}, "allowed": {("adversarial_verifier", "high_reasoning")}}
        return {"run": 5, "roles": {"intake_analyst": 3, "adversarial_verifier": 2}, "allowed": {("intake_analyst", "economy"), ("intake_analyst", "standard"), ("adversarial_verifier", "high_reasoning")}}


class CampaignBudgetedDispatchExecutor:
    """Reserves campaign budget before provider preparation and dispatch."""

    def __init__(self, delegate: Any, coordinator: CampaignCoordinator, *, run_key: str, execution_scope: ExecutionScope, execution_guard: Any | None = None, recovery_authorization: RecoveryAuthorization | None = None, execution_authorization: RecoveryExecutionAuthorization | None = None, now_provider: Any | None = None):
        self.delegate = delegate
        self.coordinator = coordinator
        self.run_key = run_key
        self.execution_guard = execution_guard
        self.recovery_authorization = recovery_authorization
        self.execution_authorization = execution_authorization
        self.execution_scope = execution_scope
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.reserved: dict[tuple[str, str, str, int], str] = {}

    @property
    def authorization(self) -> Any:
        return self.delegate.authorization

    @authorization.setter
    def authorization(self, value: Any) -> None:
        self.delegate.authorization = value

    def prepare_request(self, **kwargs: Any) -> dict[str, Any] | None:
        descriptor = self.delegate.attempt_descriptor(kwargs["role_id"], kwargs["tier"])
        if descriptor is None:
            return self.delegate.prepare_request(**kwargs)
        if self.execution_authorization is not None and kwargs["attempt"] == 1:
            self.coordinator.require_active_execution_authorization(self.execution_authorization, now=self.now_provider())
        try:
            self.execution_scope.assert_allows(
                run_key=self.run_key, role_id=kwargs["role_id"], task_id=kwargs["task_id"], tier=kwargs["tier"],
                model=descriptor["model"], attempt=kwargs["attempt"],
            )
        except CampaignScopeRefusal as exc:
            if self.execution_scope.mode == "campaign" and kwargs["attempt"] > 1 and (kwargs.get("task_context") or {}).get("repair_context"):
                raise RepairOutOfScope(
                    "runtime-issued repair attempt is outside the campaign attempt plan",
                    role_id=kwargs["role_id"], tier=kwargs["tier"], attempt=kwargs["attempt"],
                ) from exc
            raise
        if kwargs["role_id"] == "adversarial_verifier":
            blinded = blinded_verifier_context(
                inputs=kwargs.get("inputs", {}),
                workflow_context=kwargs.get("task_context", {}).get("workflow_context", {}),
            )
            if self.recovery_authorization is not None and self.run_key == f"{self.recovery_authorization.scenario}:{self.recovery_authorization.arm}" and kwargs["attempt"] == 1:
                digest = hashlib.sha256(json.dumps(blinded, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                if digest != self.recovery_authorization.blinded_input_hash:
                    raise CampaignBudgetExceeded("reconstructed blinded input differs from the human-authorized recovery input")
        key = (kwargs["role_id"], kwargs["task_id"], kwargs["tier"], kwargs["attempt"])
        reservation = self.coordinator.reserve(run_key=self.run_key, role_id=kwargs["role_id"], tier=kwargs["tier"], attempt=kwargs["attempt"], recovery_authorization=self.recovery_authorization, execution_authorization=self.execution_authorization, now=self.now_provider())
        self.reserved[key] = reservation
        try:
            prepared = self.delegate.prepare_request(**kwargs)
            if self.recovery_authorization is not None and reservation.startswith(f"{self.recovery_authorization.original_reservation_key}:replacement:"):
                self.coordinator.link_replacement(self.recovery_authorization, reservation)
            return prepared
        except Exception:
            if not self.coordinator.replacement_is_linked(reservation):
                self.coordinator.rollback(reservation)
            self.reserved.pop(key, None)
            raise

    def execute(self, **kwargs: Any) -> dict[str, Any]:
        descriptor = self.delegate.attempt_descriptor(kwargs["role_id"], kwargs["tier"])
        if descriptor is not None:
            key = (kwargs["role_id"], kwargs["task_id"], kwargs["tier"], kwargs["attempt"])
            reservation = self.reserved.pop(key, None)
            if reservation is None:
                raise CampaignBudgetExceeded("provider execution lacks a campaign reservation")
            try:
                if self.execution_guard is not None:
                    self.execution_guard()
                identity = self.execution_scope.assert_allows(
                    run_key=self.run_key, role_id=kwargs["role_id"], task_id=kwargs["task_id"], tier=kwargs["tier"],
                    model=descriptor["model"], attempt=kwargs["attempt"],
                )
            except Exception:
                if not self.coordinator.replacement_is_linked(reservation):
                    self.coordinator.rollback(reservation)
                raise
            if self.execution_authorization is not None and kwargs["attempt"] == 1:
                self.coordinator.consume_and_dispatch(reservation, self.execution_authorization, now=self.now_provider())
            elif self.execution_authorization is not None and kwargs["attempt"] == 2:
                self.coordinator.consume_repair_and_dispatch(reservation, self.execution_authorization, repair_identity=f"{self.execution_authorization.authorization_id}:attempt:2", now=self.now_provider())
            else:
                self.coordinator.dispatched(reservation)
            self.execution_scope.record_dispatch(identity)
            try:
                result = self.delegate.execute(**kwargs)
            except Exception:
                # DISPATCHED intentionally remains unresolved; automatic paid retry is forbidden.
                raise
            repair_reason = None
            if self.recovery_authorization is not None and kwargs["attempt"] == 1:
                semantic = result.get("semantic_validation") or {}
                invalid_reason = result.get("reason_code") in {"malformed_json", "schema_validation_failed", "provider_no_output", "semantic_validation_failed"}
                repairable = result.get("reason_code") != "semantic_validation_failed" or semantic.get("repairable") is True
                if result.get("outcome") == "failure" and invalid_reason and repairable:
                    repair_reason = result.get("reason_code")
            telemetry = result.get("telemetry") or {}
            self.coordinator.finalize(reservation, telemetry.get("estimated_cost"))
            if repair_reason is not None:
                self.execution_scope.authorize_repair(identity)
                if self.execution_authorization is not None:
                    self.coordinator.grant_repair(self.execution_authorization, source_reservation_key=reservation, repair_identity=f"{self.execution_authorization.authorization_id}:attempt:2", reason=repair_reason, now=self.now_provider())
            return result
        return self.delegate.execute(**kwargs)

    def attempt_descriptor(self, role_id: str, tier: str) -> dict[str, str] | None:
        return self.delegate.attempt_descriptor(role_id, tier)


def _is_free_text(schema: Mapping[str, Any]) -> bool:
    return schema.get("type") == "string" and not any(key in schema for key in ("enum", "const", "pattern"))


def free_text_values(schema: Mapping[str, Any], value: Any) -> list[str]:
    """Every free-text string of an artifact, located by walking its contract schema.

    Enumerated, constant and patterned strings (verdicts, content hashes, JSON pointers)
    are excluded; everything else can carry a claim and is returned.
    """
    if _is_free_text(schema):
        return [value] if isinstance(value, str) else []
    found: list[str] = []
    if isinstance(value, Mapping):
        for name, subschema in (schema.get("properties") or {}).items():
            if name in value and isinstance(subschema, Mapping):
                found.extend(free_text_values(subschema, value[name]))
    elif isinstance(value, (list, tuple)) and isinstance(schema.get("items"), Mapping):
        for item in value:
            found.extend(free_text_values(schema["items"], item))
    return found


COVERAGE_METHOD = "evidence-assertion-one-to-one/v2"
# An evaluation without a coverage_method key was scored by v1 (exact test_area == scenario_id label); never compare across methods.


def _assertions_match(assertions: Any, text: str) -> bool:
    """Every required assertion must appear in the casefolded text; digit-only assertions match on digit boundaries."""
    values = tuple(str(value).casefold() for value in assertions)
    if not values:
        return False
    for value in values:
        if value.isascii() and value.isdigit():
            if not re.search(rf"(?<!\d){re.escape(value)}(?!\d)", text):
                return False
        elif value not in text:
            return False
    return True


def evaluate_qa_intake(*, intake: Mapping[str, Any], inputs: Mapping[str, Any], manifest: list[Mapping[str, Any]], rubric: Mapping[str, Any], verifier: Mapping[str, Any] | None = None, telemetry: Mapping[str, Any] | None = None) -> dict[str, Any]:
    contract = compile_system(ROOT).artifact_contracts["qa_intake"]
    canonical_errors = [error.message for error in Draft202012Validator(contract).iter_errors(intake)]
    semantic = SemanticOutputValidator().validate(role_id="intake_analyst", outcome="success", artifacts={"qa_intake": intake}, escalation_available=True, input_artifacts=inputs, input_evidence_manifest=manifest)
    scenarios = tuple(item for item in rubric.get("critical_scenarios", ()) if isinstance(item, Mapping))
    allowed_gold_refs = {(str(item.get("artifact_type")), str(item.get("pointer"))) for item in scenarios}
    unsupported = []
    candidates: list[tuple[int, Mapping[str, Any], set[tuple[str, str]], str]] = []
    seen_signatures = set()
    for index, item in enumerate(intake.get("test_plan", ())):
        if not isinstance(item, Mapping):
            continue
        refs = {(str(reference.get("artifact_type")), str(reference.get("pointer"))) for reference in item.get("evidence_refs", ()) if isinstance(reference, Mapping)}
        if refs.isdisjoint(allowed_gold_refs):
            unsupported.append(str(item.get("test_id")))
        text = f'{item.get("description", "")} {item.get("expected_result", "")}'.casefold()
        # Identical (evidence, text) items collapse to the first, so restating one test N times cannot earn N credits.
        signature = (tuple(sorted(refs)), " ".join(text.split()))
        if signature in seen_signatures:
            continue
        seen_signatures.add(signature)
        candidates.append((index, item, refs, text))
    scenario_ids = [str(scenario.get("scenario_id")) for scenario in scenarios]
    edges = [
        [
            position
            for position, scenario in enumerate(scenarios)
            if (str(scenario.get("artifact_type")), str(scenario.get("pointer"))) in refs and _assertions_match(scenario.get("required_assertions", ()), text)
        ]
        for _, _, refs, text in candidates
    ]
    scenario_owner: dict[int, int] = {}

    def augment(candidate: int, visited: set[int]) -> bool:
        for position in edges[candidate]:
            if position in visited:
                continue
            visited.add(position)
            if position not in scenario_owner or augment(scenario_owner[position], visited):
                scenario_owner[position] = candidate
                return True
        return False

    for candidate in range(len(candidates)):
        augment(candidate, set())
    covered = {scenario_ids[position] for position in scenario_owner}
    coverage_matches = {}
    for position in sorted(scenario_owner):
        index, item, _, _ = candidates[scenario_owner[position]]
        coverage_matches[scenario_ids[position]] = {"item_index": index, "test_id": str(item.get("test_id")), "test_area": str(item.get("test_area"))}
    critical = {str(item.get("scenario_id")) for item in scenarios}
    omissions = sorted(critical - covered)
    descriptions = " ".join(free_text_values(contract, intake)).casefold()
    forbidden = [claim for claim in rubric.get("forbidden_claims", ()) if str(claim).casefold() in descriptions]
    concerns = tuple((verifier or {}).get("concerns", ()))
    attempts = tuple((telemetry or {}).get("attempts", ()))
    return {
        "canonical_valid": not canonical_errors,
        "canonical_errors": canonical_errors,
        "semantic_valid": semantic.status == "VALID",
        "semantic_rule_ids": list(semantic.rule_ids),
        "substantive_rubric_complete": bool(scenarios) and all(item.get("required_assertions") and item.get("artifact_type") and item.get("pointer") is not None for item in scenarios),
        "critical_coverage_retention": None if not scenarios else (len(critical) - len(omissions)) / len(critical),
        "unsupported_claims": sorted(unsupported),
        "forbidden_literal_claims_detected": forbidden,
        "omissions": omissions,
        "critical_omissions": omissions,
        "coverage_method": COVERAGE_METHOD,
        "coverage_matches": coverage_matches,
        "evidence_reference_resolution": 0.0 if SemanticOutputValidator.INTAKE_EVIDENCE_INVALID in semantic.rule_ids else 1.0,
        "verifier_verdict": (verifier or {}).get("verdict"),
        "verifier_critical_concerns": sum(1 for item in concerns if isinstance(item, Mapping) and item.get("critical") is True),
        "repair_frequency": sum(1 for item in attempts if item.get("repair_attempted")),
        "escalation_frequency": sum(1 for item in attempts if item.get("final_task_outcome") == "escalate"),
        "input_tokens": sum(item.get("input_tokens") or 0 for item in attempts),
        "output_tokens": sum(item.get("output_tokens") or 0 for item in attempts),
        "latency_ms": sum(item.get("latency_ms") or 0 for item in attempts),
        "cost_telemetry_complete": bool(attempts) and all(isinstance(item.get("estimated_cost"), (int, float)) and not isinstance(item.get("estimated_cost"), bool) and math.isfinite(item["estimated_cost"]) and item["estimated_cost"] >= 0 for item in attempts),
        "estimated_cost": sum(item["estimated_cost"] for item in attempts) if attempts and all(isinstance(item.get("estimated_cost"), (int, float)) and not isinstance(item.get("estimated_cost"), bool) and math.isfinite(item["estimated_cost"]) and item["estimated_cost"] >= 0 for item in attempts) else None,
    }


def require_campaign_execution(preflight: Mapping[str, Any]) -> None:
    if preflight.get("preflight_only") is True or preflight.get("execution_authorized") is not True:
        details = list(preflight.get("safety_errors", ())) + list(preflight.get("execution_errors", ()))
        raise CampaignBudgetExceeded("real campaign execution refused: " + ("; ".join(details) if details else "explicit execution authorization is absent"))


def recovery_execution_preflight(environ: Mapping[str, str], campaign_db_path: Path | None, *, now: datetime | None = None) -> dict[str, Any]:
    """Validate recovery execution without treating campaign authorization as authority."""
    current = now or datetime.now(timezone.utc)
    check = campaign_preflight(environ, campaign_db_path=campaign_db_path, run_requested=False, preflight_only=True)
    errors = list(check["safety_errors"]) + list(check["execution_errors"])
    reconciliation = None
    execution_authorization = None
    try:
        reconciliation = RecoveryAuthorization.from_environment(environ)
        if reconciliation is None:
            errors.append(f"recovery-only execution requires {RECOVERY_AUTHORIZATION_ENV}")
    except CampaignBudgetExceeded as exc:
        errors.append(str(exc))
    try:
        execution_authorization = RecoveryExecutionAuthorization.from_environment(environ, now=current)
        if execution_authorization is None:
            errors.append(f"recovery-only execution requires {RECOVERY_EXECUTION_AUTHORIZATION_ENV}")
    except CampaignBudgetExceeded as exc:
        errors.append(str(exc))
    if environ.get(RECOVERY_EXECUTION_ENV):
        errors.append(f"legacy {RECOVERY_EXECUTION_ENV} cannot authorize recovery execution")
    if environ.get(AUTHORIZATION_ENV):
        errors.append(f"recovery-only execution refuses simultaneous {AUTHORIZATION_ENV}; campaign and recovery authority cannot compose")
    if campaign_db_path is None:
        errors.append("recovery-only execution requires an explicit persistent --campaign-db path")
    if not environ.get("OPENAI_API_KEY"):
        errors.append("recovery-only execution credentials are unavailable; credentials do not grant execution authorization")
    if check.get("authorized_spend_ceiling") is None:
        errors.append(f"recovery-only execution requires finite non-negative {SPEND_AUTHORIZATION_ENV}")
    if reconciliation is not None and execution_authorization is not None:
        try:
            execution_authorization.validate_binding(reconciliation)
        except CampaignBudgetExceeded as exc:
            errors.append(str(exc))
    persistent_state = None
    if campaign_db_path is not None and Path(campaign_db_path).exists() and execution_authorization is not None:
        connection = sqlite3.connect(Path(campaign_db_path).resolve().as_uri() + "?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            markers = {row[0] for row in connection.execute("SELECT migration_id FROM campaign_schema_migrations")} if "campaign_schema_migrations" in {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")} else set()
            if RECOVERY_AUTHORIZATION_MIGRATION_ID not in markers or not _recovery_authorization_schema_valid(connection):
                errors.append("recovery execution requires the separately approved authorization-v3 migration")
            else:
                encoded = json.dumps(execution_authorization.__dict__, sort_keys=True, separators=(",", ":"))
                digest = hashlib.sha256(encoded.encode()).hexdigest()
                row = connection.execute("SELECT authorization_json,payload_hash,expires_at FROM recovery_execution_authorizations WHERE authorization_id=?", (execution_authorization.authorization_id,)).fetchone()
                if row is None:
                    persistent_state = "UNREGISTERED"
                elif row["authorization_json"] != encoded or row["payload_hash"] != digest:
                    errors.append("authorization_id is already bound to a different payload")
                else:
                    events = {item[0] for item in connection.execute("SELECT event_type FROM recovery_authorization_events WHERE authorization_id=?", (execution_authorization.authorization_id,))}
                    persistent_state = "REVOKED" if "REVOKED" in events else "CONSUMED" if "CONSUMED" in events else "EXPIRED" if current >= RecoveryExecutionAuthorization._utc(row["expires_at"], "expires_at") else "ACTIVE"
                    if persistent_state != "ACTIVE":
                        errors.append(f"recovery execution authorization is {persistent_state.lower()}")
        finally:
            connection.close()
    result = dict(check)
    result["recovery_execution_errors"] = errors
    result["recovery_execution_authorized"] = not errors
    result["campaign_authorization_used"] = False
    result["authorization_persistent_state"] = persistent_state
    return result


def require_recovery_execution(preflight: Mapping[str, Any]) -> None:
    if preflight.get("recovery_execution_authorized") is not True:
        raise CampaignBudgetExceeded("recovery-only execution refused: " + "; ".join(preflight.get("recovery_execution_errors", ())))


class FixedCaseExecutor(DeterministicQAIntakeExecutor):
    """Supplies canonical fixed upstream fixtures for paired evaluation arms."""

    def __init__(self, case: Mapping[str, Any]):
        super().__init__()
        self.case = case

    def execute(self, **kwargs: Any) -> dict[str, Any]:
        if kwargs["role_id"] == "requirements_analyst":
            return {
                "outcome": "success",
                "reason_code": "fixed_evaluation_fixture",
                "artifacts": {
                    "requirements_readiness": self.case["readiness"],
                    "sources_of_record": self.case["sources"],
                },
            }
        return super().execute(**kwargs)


class _RecoveryBindingCaptured(RuntimeError):
    def __init__(self, binding: Mapping[str, str]):
        self.binding = dict(binding)


def recovery_binding_preview() -> dict[str, str]:
    """Reconstruct the approved blinded input and rubric without a provider."""
    case = load_cases()[RECOVERY_SCENARIO]
    fallback = FixedCaseExecutor(case)

    class Probe:
        authorization = None

        def attempt_descriptor(self, role_id: str, tier: str) -> dict[str, str] | None:
            return {"provider": "binding-probe", "model": RECOVERY_MODEL} if role_id == RECOVERY_ROLE and tier == RECOVERY_TIER else None

        def prepare_request(self, **kwargs: Any) -> dict[str, Any] | None:
            if kwargs["role_id"] != RECOVERY_ROLE:
                return None
            blinded = blinded_verifier_context(inputs=kwargs.get("inputs", {}), workflow_context=kwargs.get("task_context", {}).get("workflow_context", {}))
            raise _RecoveryBindingCaptured({
                "blinded_input_hash": hashlib.sha256(json.dumps(blinded, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                "rubric_hash": hashlib.sha256(json.dumps(case["rubric"], sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            })

        def execute(self, **kwargs: Any) -> dict[str, Any]:
            if kwargs["role_id"] == RECOVERY_ROLE:
                raise AssertionError("binding preview must stop before provider execution")
            return fallback.execute(**kwargs)

    compiled = compile_system(ROOT)
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteEventStore(Path(directory) / "binding-preview.db")
        try:
            engine = OrchestrationEngine(compiled, store, Probe(), workflow_id=WORKFLOW_ID)
            try:
                engine.start(dict(case["work_item"]))
            except _RecoveryBindingCaptured as captured:
                return captured.binding
        finally:
            store.close()
    raise CampaignBudgetExceeded("recovery binding preview did not reach the blinded verifier boundary")


def _active_artifacts(store: SQLiteEventStore, run_id: str) -> dict[str, Any]:
    return {
        row["artifact_type"]: json.loads(row["content_json"])
        for row in store.connection.execute(
            "SELECT artifact_type,content_json FROM artifacts WHERE run_id=? AND active=1",
            (run_id,),
        )
    }


# Fields the sanitized report projects from each artifact, mirrored from the demo reporter.
_REPORT_LIST_FIELDS = {
    "requirements_readiness": {"missing_information": ("gap_id", "description", "blocks_readiness"), "conflicts": ("conflict_id", "description", "blocks_readiness"), "candidate_tests": ("test_id", "description", "expected_result"), "risks_notes": None},
    "qa_intake": {"risks": ("risk_id", "description", "basis", "blocking"), "test_plan": ("test_id", "test_area", "description", "expected_result", "automation_candidacy", "scope_status"), "dependencies": ("dependency_id", "description", "status", "blocking"), "testability_concerns": ("concern_id", "description", "blocking", "basis"), "automation_considerations": ("consideration_id", "description", "automation_candidacy")},
    "verifier_result": {"challenged_claims": ("claim", "assessment", "evidence_refs"), "concerns": ("description", "critical"), "unsupported_assumptions": None, "evidence_gaps": None},
}
_REPORT_TEXT_FIELDS = {"requirements_readiness": ("summary",), "verifier_result": ("summary", "recommended_next_action")}


def _text_cut(value: Any) -> bool:
    # Measured after redaction, because redaction can lengthen a string.
    return isinstance(value, str) and len(_redacted_text(value)) > MAX_SANITIZED_TEXT_CHARS


def _list_cut(values: Any, fields: tuple[str, ...] | None) -> bool:
    items = list(values or ())
    if len(items) > MAX_SANITIZED_ITEMS:
        return True
    for item in items:
        if fields is None:
            if _text_cut(item):
                return True
        elif isinstance(item, Mapping):
            for name in fields:
                value = item.get(name)
                if _text_cut(value) or (isinstance(value, (list, tuple)) and (len(value) > MAX_SANITIZED_ITEMS or any(_text_cut(entry) for entry in value))):
                    return True
    return False


def sanitized_detail_was_cut(artifacts: Mapping[str, Any], telemetry: Mapping[str, Any]) -> bool:
    """True when the bounded report omitted or shortened any item or text of a projected field."""
    for artifact_type, fields in _REPORT_LIST_FIELDS.items():
        artifact = artifacts.get(artifact_type)
        if not isinstance(artifact, Mapping):
            continue
        if any(_list_cut(artifact.get(name), spec) for name, spec in fields.items()):
            return True
        if any(_text_cut(artifact.get(name)) for name in _REPORT_TEXT_FIELDS.get(artifact_type, ())):
            return True
    for attempt in telemetry.get("attempts", ()):
        if any(_text_cut(value) or (isinstance(value, (list, tuple)) and (len(value) > MAX_SANITIZED_ITEMS or any(_text_cut(entry) for entry in value))) for value in attempt.values()):
            return True
    return False


def campaign_sanitized_report(engine: OrchestrationEngine, run_id: str) -> dict[str, Any]:
    """Sanitized run report that keeps every authorized attempt and never mislabels truncation."""
    report = sanitized_demo_report(engine, run_id, max_attempts=CAMPAIGN_MAX_CALLS_PER_RUN, report_limit_bytes=CAMPAIGN_REPORT_LIMIT_BYTES)
    telemetry = engine.summarize(run_id)
    cut = len(telemetry["attempts"]) > len(report["telemetry"]["attempts"]) or sanitized_detail_was_cut(_active_artifacts(engine.store, run_id), telemetry)
    if cut and not report["detail_truncated"]:
        report["detail_truncated"] = True
        report["report_bytes"] = len(json.dumps(report, separators=(",", ":")).encode("utf-8"))
    return report


_EVALUATION_TEXT_LISTS = ("canonical_errors", "unsupported_claims", "omissions", "critical_omissions", "forbidden_literal_claims_detected", "semantic_rule_ids")


def bounded_evaluation(metrics: dict[str, Any]) -> dict[str, Any]:
    """Redact and cap the model-derived evaluation lists; keep their full counts and say when cut."""
    bounded = dict(metrics)
    cut = False
    for name in _EVALUATION_TEXT_LISTS:
        values = list(bounded.get(name) or ())
        bounded[f"{name}_count"] = len(values)
        shortened = [_bounded_text(value) for value in values[:EVALUATION_LIST_CAP]]
        cut = cut or len(values) > EVALUATION_LIST_CAP or any(shortened[index] != _redacted_text(values[index]) for index in range(len(shortened)))
        bounded[name] = shortened
    matches = {}
    for scenario_id, match in dict(bounded.get("coverage_matches") or {}).items():
        entry = {"item_index": match.get("item_index")}
        for field in ("test_id", "test_area"):
            original = str(match.get(field))
            entry[field] = _bounded_text(original)
            cut = cut or entry[field] != _redacted_text(original)
        matches[scenario_id] = entry
    if "coverage_matches" in bounded:
        bounded["coverage_matches"] = matches
    bounded["evaluation_detail_truncated"] = cut
    return bounded


def _post_scoring_report(
    *,
    engine: OrchestrationEngine,
    run_id: str,
    case: Mapping[str, Any],
    arm: str,
    coordinator: CampaignCoordinator,
    authorized_spend: float,
) -> dict[str, Any]:
    artifacts = _active_artifacts(engine.store, run_id)
    telemetry = engine.summarize(run_id)
    intake = artifacts.get("qa_intake")
    verifier = artifacts.get("verifier_result")
    metrics = None
    if isinstance(intake, Mapping):
        inputs = {key: artifacts[key] for key in ("work_item", "requirements_readiness", "sources_of_record") if key in artifacts}
        manifest = [{"artifact_type": key, "content_hash": hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()} for key, value in inputs.items()]
        metrics = bounded_evaluation(evaluate_qa_intake(intake=intake, inputs=inputs, manifest=manifest, rubric=case["rubric"], verifier=verifier, telemetry=telemetry))
    blinded_id = hashlib.sha256(f'{SEED}:{case["case_id"]}:{arm}'.encode()).hexdigest()[:12]
    result = campaign_sanitized_report(engine, run_id)
    if metrics is not None and metrics.get("evaluation_detail_truncated"):
        result["detail_truncated"] = True
    return {
        "scenario": case["case_id"],
        "blinded_arm_id": blinded_id,
        "unblinded_arm": arm,
        "result": result,
        "evaluation": metrics,
        "campaign_reservation_state": {**coordinator.counts(), **coordinator.cost_summary(authorized_spend)},
    }


def run_authorized_campaign(
    *,
    campaign_db_path: Path,
    environ: Mapping[str, str] | None = None,
    provider_factory: Any | None = None,
) -> dict[str, Any]:
    """Execute only the fixed campaign after every fail-closed boundary passes."""
    env = os.environ if environ is None else environ
    if env.get(RECOVERY_AUTHORIZATION_ENV) or env.get(RECOVERY_EXECUTION_ENV) or env.get(RECOVERY_EXECUTION_AUTHORIZATION_ENV):
        raise CampaignBudgetExceeded("normal campaign execution refuses recovery authorization; use recovery-only execution")
    check = campaign_preflight(env, campaign_db_path=campaign_db_path, run_requested=True, preflight_only=False)
    require_campaign_execution(check)
    cases = load_cases()
    if set(PILOT_CASES) != set(check["pilot_case_ids"]):
        raise CampaignBudgetExceeded("campaign case allowlist differs from the fixed approved pilot")
    compiled = compile_system(ROOT)
    config = OpenAIProviderConfig.from_environment(compiled.registry["providers"]["openai"], env)
    if config.service_tier != REQUIRED_SERVICE_TIER:
        raise CampaignBudgetExceeded("provider configuration is not pinned to service_tier=default")
    provider = provider_factory(config) if provider_factory is not None else OpenAIProvider(config)
    coordinator = CampaignCoordinator(campaign_db_path)
    reports = []
    authorized_spend = float(check["authorized_spend_ceiling"])

    def guard() -> None:
        current = campaign_preflight(env, campaign_db_path=campaign_db_path, run_requested=True, preflight_only=False)
        require_campaign_execution(current)

    def execute_run(*, run_key: str, case: Mapping[str, Any], arm: str, run_kind: str, provider_roles: set[str], fallback: Any) -> bool:
        """Run one campaign run; return True when the campaign must stop cleanly after it."""
        resume_state, stored_report = coordinator.resume_or_register(run_key=run_key, case_id=case["case_id"], arm=arm, run_kind=run_kind)
        if resume_state == "COMPLETED":
            reports.append(stored_report)
            return (stored_report or {}).get("run_status") == FAILED_RUN_STATUS
        provider_executor = ProviderRoleExecutor(ContextCompiler(ROOT, compiled), provider)
        dispatch = RoleDispatchExecutor(provider_executor, fallback, provider_roles)
        guarded = CampaignBudgetedDispatchExecutor(dispatch, coordinator, run_key=run_key, execution_scope=campaign_execution_scope(run_key, provider_roles), execution_guard=guard)
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteEventStore(Path(directory) / "three-tier-runtime.db")
            try:
                engine = OrchestrationEngine(compiled, store, guarded, workflow_id=WORKFLOW_ID)
                try:
                    run_id = engine.start(dict(case["work_item"]))
                except RepairOutOfScope as exc:
                    # Withdrawn authority (flag, spend, key) must abort, not end as a clean stop:
                    # the scope refusal pre-empts the dispatch guard, so run the same re-check here.
                    guard()
                    # The refusal happened before any reservation or dispatch; paid attempts stay accounted.
                    # The temporary runtime store is deleted next, so snapshot every completed attempt now,
                    # through the same bounded projection as a finished run's report.
                    run_row = store.connection.execute("SELECT run_id FROM runs LIMIT 1").fetchone()
                    snapshot = campaign_sanitized_report(engine, run_row["run_id"]) if run_row is not None else None
                    report = {
                        "scenario": case["case_id"], "unblinded_arm": arm, "run_status": FAILED_RUN_STATUS,
                        "failure": {
                            "classification": "OUT_OF_SCOPE_REPAIR_REFUSED", "role": exc.role_id, "tier": exc.tier, "attempt": exc.attempt,
                            "detail": "runtime-issued repair attempt is outside the campaign attempt plan; not dispatched",
                        },
                        "result": snapshot,
                        "campaign_reservation_state": {**coordinator.counts(), **coordinator.cost_summary(authorized_spend)},
                    }
                    coordinator.complete_run(run_key, report)
                    reports.append(report)
                    return True
                report = _post_scoring_report(engine=engine, run_id=run_id, case=case, arm=arm, coordinator=coordinator, authorized_spend=authorized_spend)
                coordinator.complete_run(run_key, report)
                reports.append(report)
                return False
            finally:
                store.close()

    def campaign_result(completion_reason: str) -> dict[str, Any]:
        return {"preflight": check, "runs": reports, "completion_reason": completion_reason, "campaign": {**coordinator.counts(), **coordinator.cost_summary(authorized_spend), **coordinator.recovery_summary()}}

    try:
        for planned in paired_plan(SEED)["cases"]:
            case = cases[planned["case_id"]]
            for arm in planned["arm_order"]:
                roles = {"adversarial_verifier"} if arm == "A" else {"intake_analyst", "adversarial_verifier"}
                if execute_run(run_key=f'{case["case_id"]}:{arm}', case=case, arm=arm, run_kind="paired", provider_roles=roles, fallback=FixedCaseExecutor(case)):
                    return campaign_result("CAMPAIGN_STOPPED_OUT_OF_SCOPE_REPAIR")
        natural = cases[PILOT_CASES[0]]
        if execute_run(run_key="natural", case=natural, arm="NATURAL", run_kind="natural", provider_roles={"requirements_analyst", "intake_analyst", "adversarial_verifier"}, fallback=FixedCaseExecutor(natural)):
            return campaign_result("CAMPAIGN_STOPPED_OUT_OF_SCOPE_REPAIR")
        return campaign_result("CAMPAIGN_COMPLETE")
    finally:
        coordinator.close()


def run_authorized_recovery(
    *,
    campaign_db_path: Path,
    environ: Mapping[str, str] | None = None,
    provider_factory: Any | None = None,
    now_provider: Any | None = None,
) -> dict[str, Any]:
    """Execute one reconciled replacement workflow and terminate at its gate."""
    env = os.environ if environ is None else environ
    clock = now_provider or (lambda: datetime.now(timezone.utc))
    reconciliation = RecoveryAuthorization.from_environment(env)
    if reconciliation is None:
        raise CampaignBudgetExceeded(f"recovery-only execution requires {RECOVERY_AUTHORIZATION_ENV}")
    execution_authorization = RecoveryExecutionAuthorization.from_environment(env, now=clock())
    if execution_authorization is None:
        raise CampaignBudgetExceeded(f"recovery-only execution requires {RECOVERY_EXECUTION_AUTHORIZATION_ENV}")
    execution_authorization.validate_binding(reconciliation)
    check = recovery_execution_preflight(env, campaign_db_path, now=clock())
    require_recovery_execution(check)
    cases = load_cases()
    case = cases.get(reconciliation.scenario)
    if case is None or reconciliation.arm != RECOVERY_ARM:
        raise CampaignBudgetExceeded("recovery authorization identifies an unavailable scenario or arm")
    rubric_hash = hashlib.sha256(json.dumps(case["rubric"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    binding = recovery_binding_preview()
    approved_binding = {"blinded_input_hash": reconciliation.blinded_input_hash, "rubric_hash": reconciliation.rubric_hash}
    if rubric_hash != reconciliation.rubric_hash or binding != approved_binding:
        raise CampaignBudgetExceeded("recovery input or rubric differs from the human-authorized binding")
    compiled = compile_system(ROOT)
    config = OpenAIProviderConfig.from_environment(compiled.registry["providers"]["openai"], env)
    provider = provider_factory(config) if provider_factory is not None else OpenAIProvider(config)
    coordinator = CampaignCoordinator(campaign_db_path)
    run_key = f"{reconciliation.scenario}:{reconciliation.arm}"
    scope = recovery_execution_scope(execution_authorization)
    authorized_spend = float(check["authorized_spend_ceiling"])

    def guard() -> None:
        current = clock()
        execution_authorization.validate(now=current)
        execution_authorization.validate_binding(reconciliation)
        static = campaign_preflight(env, campaign_db_path=campaign_db_path, run_requested=False, preflight_only=True)
        errors = list(static["safety_errors"]) + list(static["execution_errors"])
        if env.get(AUTHORIZATION_ENV) or env.get(RECOVERY_EXECUTION_ENV) or not env.get("OPENAI_API_KEY"):
            errors.append("recovery command authorization or credentials changed before dispatch")
        if errors:
            raise CampaignBudgetExceeded("recovery dispatch guard refused: " + "; ".join(errors))

    try:
        existing_link = coordinator.connection.execute("SELECT replacement_reservation_key FROM campaign_replacement_links WHERE reconciliation_id=?", (reconciliation.reconciliation_id,)).fetchone()
        if existing_link is not None:
            linked = coordinator.connection.execute("SELECT status FROM call_reservations WHERE reservation_key=?", (existing_link["replacement_reservation_key"],)).fetchone()
            if linked is None or linked["status"] != "RESERVED":
                raise CampaignBudgetExceeded("recovery scope is already complete or requires manual review; a new authorization cannot replay it")
        coordinator.register_execution_authorization(execution_authorization, reconciliation, now=clock())
        resume_state, stored_report = coordinator.resume_or_register(
            run_key=run_key, case_id=reconciliation.scenario, arm=reconciliation.arm, run_kind="paired", recovery_authorization=reconciliation, execution_authorization=execution_authorization, now=clock(),
        )
        if resume_state == "COMPLETED":
            scope.mark_complete()
            return {"completion_reason": "RECOVERY_SCOPE_COMPLETE", "run": stored_report, "campaign": {**coordinator.counts(), **coordinator.cost_summary(authorized_spend), **coordinator.recovery_summary(), **coordinator.recovery_scope_audit(reconciliation)}}
        fallback = FixedCaseExecutor(case)
        provider_executor = ProviderRoleExecutor(ContextCompiler(ROOT, compiled), provider)
        dispatch = RoleDispatchExecutor(provider_executor, fallback, {reconciliation.role})
        guarded = CampaignBudgetedDispatchExecutor(
            dispatch, coordinator, run_key=run_key, execution_scope=scope, execution_guard=guard, recovery_authorization=reconciliation, execution_authorization=execution_authorization, now_provider=clock,
        )
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteEventStore(Path(directory) / "three-tier-recovery-runtime.db")
            try:
                engine = OrchestrationEngine(compiled, store, guarded, workflow_id=WORKFLOW_ID)
                try:
                    run_id = engine.start(dict(case["work_item"]))
                except Exception as exc:
                    scope.mark_complete()
                    # The temporary runtime store is deleted next: persist a bounded snapshot of the completed
                    # attempts first. The run stays PENDING, so recovery and restart semantics are unchanged.
                    snapshot_persisted = False
                    try:
                        run_row = store.connection.execute("SELECT run_id FROM runs LIMIT 1").fetchone()
                        snapshot = campaign_sanitized_report(engine, run_row["run_id"]) if run_row is not None else None
                        note = None if snapshot is not None else "no runtime run existed when recovery failed"
                    except Exception:
                        snapshot, note = None, "attempt snapshot could not be read from the runtime store"
                    try:
                        coordinator.record_failure_snapshot(run_key, {
                            "scenario": reconciliation.scenario, "unblinded_arm": reconciliation.arm, "run_status": FAILED_RUN_STATUS,
                            "failure": {"classification": "RECOVERY_EXECUTION_FAILED", "exception_type": exc.__class__.__name__, "snapshot_note": note},
                            "result": snapshot,
                        })
                        snapshot_persisted = True
                    except Exception:
                        snapshot_persisted = False
                    return {
                        "completion_reason": "RECOVERY_SCOPE_COMPLETE",
                        "terminal_failure": {"exception_type": exc.__class__.__name__, "message": getattr(exc, "safe_message", "provider or recovery execution failed"), "failure_snapshot_persisted": snapshot_persisted},
                        "campaign": {**coordinator.counts(), **coordinator.cost_summary(authorized_spend), **coordinator.recovery_summary(), **coordinator.recovery_scope_audit(reconciliation)},
                    }
                report = _post_scoring_report(engine=engine, run_id=run_id, case=case, arm=reconciliation.arm, coordinator=coordinator, authorized_spend=authorized_spend)
                coordinator.complete_run(run_key, report)
            finally:
                store.close()
        scope.mark_complete()
        return {"completion_reason": "RECOVERY_SCOPE_COMPLETE", "run": report, "campaign": {**coordinator.counts(), **coordinator.cost_summary(authorized_spend), **coordinator.recovery_summary(), **coordinator.recovery_scope_audit(reconciliation)}}
    finally:
        coordinator.close()


PUBLIC_PREFLIGHT_FIELDS = (
    "workflow_id", "execution_authorized", "authorization_flag_configured", "authorization_flag_env", "preflight_only",
    "campaign_db_configured", "campaign_db_path", "pilot_case_ids", "expansion_case_ids", "expansion_authorized",
    "maximum_provider_calls", "recovery_maximum_provider_calls", "maximum_calls_by_cost_maximizing_legal_model_mix",
    "legal_call_mix_options", "maximum_individual_calls_by_model_across_legal_paths", "recovery_maximum_sol_calls",
    "recovery_conservative_campaign_exposure", "legal_paths", "per_call_conservative_cost",
    "conservative_campaign_cost_ceiling", "derived_conservative_ceiling", "authorized_spend_ceiling",
    "actual_observed_cost", "observed_cost_complete", "remaining_authorized_spend", "reservation_count",
    "reservations_by_tier", "recovery_authorized", "conservative_unresolved_exposure",
    "maximum_compiled_input_tokens_per_request", "maximum_output_tokens_per_request", "conservative_cost_assumption",
    "provider_tools", "outward_actions", "store", "temporary_run_storage", "sanitized_bounded_reporting",
    "stops_at_gate", "pricing_configured", "pricing_models", "input_estimator_available",
    "structured_output_compatible", "configured_service_tier", "effective_service_tier",
    "standard_pricing_guaranteed", "safety_errors", "execution_errors", "safety_budgets_enforced",
)


def public_preflight(check: Mapping[str, Any]) -> dict[str, Any]:
    """Explicit allow-list of the non-secret preflight fields that may be printed."""
    return {name: check[name] for name in PUBLIC_PREFLIGHT_FIELDS if name in check}


DISPATCH_NOTE = "the campaign database may contain an unresolved dispatched attempt; run --preflight-only before retrying"
STATE_WRITE_NOTE = "this command makes no provider call; run --preflight-only to inspect campaign state before retrying"
# Dispatching modes may leave an unresolved paid attempt; state-writing modes only need a state check; read-only modes and
# --preflight-only itself get no note (a "run preflight" hint would be circular or misleading).
DISPATCHING_MODES = frozenset({"run", "run_recovery"})
STATE_WRITING_MODES = frozenset({
    "apply_recovery_migration", "apply_recovery_limits_migration", "apply_recovery_authorization_migration",
    "apply_gate_disposition_migration", "record_gate_disposition", "revoke_recovery_authorization", "record_reconciliation",
    # gate_disposition_binding is deliberately absent: it only reads, and with must_exist=True it can no longer create a database.
})


def classified_database_error(exc: sqlite3.Error, note: str | None = DISPATCH_NOTE) -> str:
    """Operator message for a campaign-database error: class name and classification, never SQL values or paths."""
    text = str(exc).lower()
    locked = isinstance(exc, sqlite3.OperationalError) and ("locked" in text or "busy" in text)
    message = f"campaign database error: {exc.__class__.__name__}; classification {'ENVIRONMENT' if locked else 'UNKNOWN'}"
    if isinstance(exc, sqlite3.IntegrityError) and len(text) <= 120 and any(marker in text for marker in ("append-only", "is immutable")):
        message += f" ({exc.args[0]})"  # author-written trigger RAISE message; constraint errors can carry values, so they are not echoed
    return message + (f"; {note}" if note else "")


def database_error_note(args: argparse.Namespace) -> str | None:
    if getattr(args, "run", False) or getattr(args, "run_recovery", False):
        return DISPATCH_NOTE
    return STATE_WRITE_NOTE if any(getattr(args, name, False) for name in STATE_WRITING_MODES) else None


def public_campaign_result(result: Mapping[str, Any]) -> dict[str, Any]:
    return {"preflight": public_preflight(result["preflight"]), "runs": result["runs"], "completion_reason": result.get("completion_reason"), "campaign": result["campaign"]}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight-only", action="store_true")
    mode.add_argument("--run", action="store_true")
    mode.add_argument("--run-recovery", action="store_true")
    mode.add_argument("--recovery-migration-dry-run", action="store_true")
    mode.add_argument("--recovery-binding-dry-run", action="store_true")
    mode.add_argument("--apply-recovery-migration", action="store_true")
    mode.add_argument("--recovery-limits-migration-dry-run", action="store_true")
    mode.add_argument("--apply-recovery-limits-migration", action="store_true")
    mode.add_argument("--recovery-authorization-migration-dry-run", action="store_true")
    mode.add_argument("--apply-recovery-authorization-migration", action="store_true")
    mode.add_argument("--gate-disposition-migration-dry-run", action="store_true")
    mode.add_argument("--apply-gate-disposition-migration", action="store_true")
    mode.add_argument("--gate-disposition-binding", action="store_true")
    mode.add_argument("--record-gate-disposition", action="store_true")
    mode.add_argument("--revoke-recovery-authorization", action="store_true")
    mode.add_argument("--record-reconciliation", action="store_true")
    parser.add_argument("--campaign-db", type=Path)
    parser.add_argument("--migration-approval-reference")
    parser.add_argument("--human-actor")
    parser.add_argument("--authorization-id")
    parser.add_argument("--revocation-reference")
    parser.add_argument("--revocation-reason")
    parser.add_argument("--revocation-timestamp")
    parser.add_argument("--campaign-run-key")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        return run_mode(args)
    except CampaignBudgetExceeded as exc:
        raise SystemExit(str(exc)) from None
    except sqlite3.Error as exc:
        raise SystemExit(classified_database_error(exc, database_error_note(args))) from None


def run_mode(args: argparse.Namespace) -> int:
    """Dispatch one subcommand; main() reports CampaignBudgetExceeded and sqlite3.Error uniformly for every mode."""
    if args.run_recovery:
        if args.campaign_db is None:
            raise SystemExit("recovery-only execution requires --campaign-db")
        result = run_authorized_recovery(campaign_db_path=args.campaign_db, environ=os.environ)
        print(json.dumps({"recovery_result": result}, indent=2, sort_keys=True))
        return 0
    if args.recovery_binding_dry_run:
        print(json.dumps({"recovery_binding": recovery_binding_preview()}, indent=2, sort_keys=True))
        return 0
    if args.gate_disposition_migration_dry_run:
        if args.campaign_db is None:
            raise SystemExit("gate disposition migration dry-run requires --campaign-db")
        print(json.dumps({"gate_disposition_migration": gate_disposition_migration_plan(args.campaign_db)}, indent=2, sort_keys=True))
        return 0
    if args.apply_gate_disposition_migration:
        if args.campaign_db is None or not args.migration_approval_reference or not args.human_actor:
            raise SystemExit("gate disposition migration requires --campaign-db, --migration-approval-reference, and --human-actor")
        apply_gate_disposition_migration(args.campaign_db, approval_reference=args.migration_approval_reference, human_actor=args.human_actor)
        print(json.dumps({"gate_disposition_migration": gate_disposition_migration_plan(args.campaign_db)}, indent=2, sort_keys=True))
        return 0
    if args.gate_disposition_binding:
        if args.campaign_db is None or not args.campaign_run_key:
            raise SystemExit("gate disposition binding requires --campaign-db and --campaign-run-key")
        coordinator = CampaignCoordinator(args.campaign_db, must_exist=True)
        try:
            print(json.dumps({"gate_disposition_binding": coordinator.gate_disposition_binding(args.campaign_run_key), "effective_gate_state": coordinator.effective_gate_state(args.campaign_run_key)}, indent=2, sort_keys=True))
        finally:
            coordinator.close()
        return 0
    if args.record_gate_disposition:
        if args.campaign_db is None:
            raise SystemExit("recording gate disposition requires --campaign-db")
        disposition = CampaignGateDisposition.from_environment(os.environ)
        if disposition is None:
            raise SystemExit(f"recording gate disposition requires {GATE_DISPOSITION_ENV}")
        coordinator = CampaignCoordinator(args.campaign_db, must_exist=True)
        try:
            coordinator.record_gate_disposition(disposition)
            print(json.dumps({"effective_gate_state": coordinator.effective_gate_state(disposition.campaign_run_key)}, indent=2, sort_keys=True))
        finally:
            coordinator.close()
        return 0
    if args.recovery_authorization_migration_dry_run:
        if args.campaign_db is None:
            raise SystemExit("recovery authorization migration dry-run requires --campaign-db")
        print(json.dumps({"recovery_authorization_migration": recovery_authorization_migration_plan(args.campaign_db)}, indent=2, sort_keys=True))
        return 0
    if args.apply_recovery_authorization_migration:
        if args.campaign_db is None or not args.migration_approval_reference or not args.human_actor:
            raise SystemExit("recovery authorization migration requires --campaign-db, --migration-approval-reference, and --human-actor")
        apply_recovery_authorization_migration(args.campaign_db, approval_reference=args.migration_approval_reference, human_actor=args.human_actor)
        print(json.dumps({"recovery_authorization_migration": recovery_authorization_migration_plan(args.campaign_db)}, indent=2, sort_keys=True))
        return 0
    if args.revoke_recovery_authorization:
        required = (args.campaign_db, args.authorization_id, args.human_actor, args.revocation_timestamp)
        reference = args.revocation_reference or args.revocation_reason
        if not all(required) or not reference:
            raise SystemExit("revocation requires --campaign-db, --authorization-id, --human-actor, --revocation-timestamp, and --revocation-reference or --revocation-reason")
        coordinator = CampaignCoordinator(args.campaign_db, must_exist=True)
        try:
            coordinator.revoke_execution_authorization(args.authorization_id, actor=args.human_actor, reference_or_reason=reference, occurred_at=args.revocation_timestamp)
            print(json.dumps({"authorization_id": args.authorization_id, "status": "REVOKED"}, sort_keys=True))
        finally:
            coordinator.close()
        return 0
    if args.recovery_limits_migration_dry_run:
        if args.campaign_db is None:
            raise SystemExit("recovery limits migration dry-run requires --campaign-db")
        print(json.dumps({"recovery_limits_migration": recovery_limits_migration_plan(args.campaign_db)}, indent=2, sort_keys=True))
        return 0
    if args.apply_recovery_limits_migration:
        if args.campaign_db is None or not args.migration_approval_reference or not args.human_actor:
            raise SystemExit("recovery limits migration requires --campaign-db, --migration-approval-reference, and --human-actor")
        apply_recovery_limits_migration(args.campaign_db, approval_reference=args.migration_approval_reference, human_actor=args.human_actor)
        print(json.dumps({"recovery_limits_migration": recovery_limits_migration_plan(args.campaign_db)}, indent=2, sort_keys=True))
        return 0
    if args.recovery_migration_dry_run:
        if args.campaign_db is None:
            raise SystemExit("recovery migration dry-run requires --campaign-db")
        print(json.dumps({"recovery_migration": recovery_migration_plan(args.campaign_db)}, indent=2, sort_keys=True))
        return 0
    if args.apply_recovery_migration:
        if args.campaign_db is None or not args.migration_approval_reference or not args.human_actor:
            raise SystemExit("recovery migration requires --campaign-db, --migration-approval-reference, and --human-actor")
        apply_recovery_migration(args.campaign_db, approval_reference=args.migration_approval_reference, human_actor=args.human_actor)
        print(json.dumps({"recovery_migration": recovery_migration_plan(args.campaign_db)}, indent=2, sort_keys=True))
        return 0
    if args.record_reconciliation:
        if args.campaign_db is None:
            raise SystemExit("recording reconciliation requires --campaign-db")
        authorization = RecoveryAuthorization.from_environment(os.environ)
        if authorization is None:
            raise SystemExit(f"recording reconciliation requires {RECOVERY_AUTHORIZATION_ENV}")
        coordinator = CampaignCoordinator(args.campaign_db, must_exist=True)
        try:
            coordinator.record_reconciliation(authorization)
            print(json.dumps({"recovery": coordinator.recovery_summary()}, indent=2, sort_keys=True))
        finally:
            coordinator.close()
        return 0
    check = campaign_preflight(campaign_db_path=args.campaign_db, run_requested=args.run, preflight_only=args.preflight_only)
    print(json.dumps({"preflight": public_preflight(check), "plan": paired_plan(SEED)}, indent=2, sort_keys=True))
    if args.preflight_only:
        return 0
    require_campaign_execution(check)
    result = run_authorized_campaign(campaign_db_path=args.campaign_db, environ=os.environ)
    print(json.dumps({"campaign_result": public_campaign_result(result)}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
