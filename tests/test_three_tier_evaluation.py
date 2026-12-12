
import copy
import contextlib
import io
import json
import hashlib
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


from orchestration.providers.base import ExecutionResult, ExecutionTelemetry
from orchestration.runtime import content_hash
from tests.three_tier_support import estimator_patch
from tests.qa_intake_support import inputs_for, manifest_for, ref, valid_intake, verifier_result
from tools.three_tier_evaluation import (
    bounded_evaluation,
    AUTHORIZATION_ENV,
    CAMPAIGN_MAX_CALLS,
    SPEND_AUTHORIZATION_ENV,
    CampaignBudgetedDispatchExecutor,
    CampaignBudgetExceeded,
    CampaignCoordinator,
    CampaignGateDisposition,
    ExecutionScope,
    RecoveryAuthorization,
    RecoveryExecutionAuthorization,
    RECOVERY_AUTHORIZATION_ENV,
    RECOVERY_EXECUTION_ENV,
    RECOVERY_EXECUTION_AUTHORIZATION_ENV,
    RECOVERY_AUTHORIZATION_MIGRATION_ID,
    GATE_DISPOSITION_ENV,
    GATE_DISPOSITION_MIGRATION_ID,
    RECOVERY_CAMPAIGN_EXPOSURE,
    RECOVERY_CONSERVATIVE_COST,
    RECOVERY_ORIGINAL_RESERVATION,
    RECOVERY_LIMITS_MIGRATION_ID,
    apply_recovery_migration,
    apply_recovery_limits_migration,
    apply_recovery_authorization_migration,
    apply_gate_disposition_migration,
    blinded_verifier_context,
    campaign_preflight,
    campaign_execution_scope,
    conservative_campaign_ceiling,
    evaluate_qa_intake,
    load_cases,
    paired_plan,
    recovery_migration_plan,
    recovery_limits_migration_plan,
    recovery_binding_preview,
    recovery_execution_preflight,
    recovery_execution_scope,
    recovery_authorization_migration_plan,
    gate_disposition_migration_plan,
    require_campaign_execution,
    run_authorized_campaign,
    run_authorized_recovery,
    main as campaign_main,
)


ROOT = Path(__file__).resolve().parents[1]


_ESTIMATOR = estimator_patch(True)


def setUpModule():
    _ESTIMATOR.start()


def tearDownModule():
    _ESTIMATOR.stop()



def campaign_env(**overrides):
    pricing = {
        "gpt-5.6-luna": {"input_per_million": .20, "cached_input_per_million": .02, "cache_write_per_million": .25, "output_per_million": 1.20},
        "gpt-5.6-terra": {"input_per_million": 2, "cached_input_per_million": .2, "cache_write_per_million": 2.5, "output_per_million": 12},
        "gpt-5.6-sol": {"input_per_million": 4, "cached_input_per_million": .4, "cache_write_per_million": 5, "output_per_million": 20},
    }
    env = {
        "OPENAI_API_KEY": "synthetic-offline-only",
        "AQP_OPENAI_MODEL_ECONOMY": "gpt-5.6-luna",
        "AQP_OPENAI_MODEL_STANDARD": "gpt-5.6-terra",
        "AQP_OPENAI_MODEL_HIGH_REASONING": "gpt-5.6-sol",
        "AQP_OPENAI_MAX_INPUT_TOKENS": "32000",
        "AQP_OPENAI_MAX_OUTPUT_TOKENS": "4096",
        "AQP_OPENAI_PRICING_JSON": json.dumps(pricing),
        "AQP_OPENAI_SERVICE_TIER": "default",
        SPEND_AUTHORIZATION_ENV: "6.00",
    }
    env.update(overrides)
    return env


def recovery_authorization(**overrides):
    case = load_cases()["explicit-calculator"]
    values = {
        "reconciliation_id": "reconcile-explicit-a-001",
        "approval_reference": "human-review-2026-09-01",
        "human_actor": "test-human",
        "decision_timestamp": "2026-09-01T23:30:00+00:00",
        "reason": "Network failure after local dispatch boundary.",
        "evidence_summary": "Provider receipt and billing remain unknown.",
        "blinded_input_hash": "0" * 64,
        "rubric_hash": hashlib.sha256(json.dumps(case["rubric"], sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
    }
    values.update(overrides)
    return RecoveryAuthorization(**values)


def recovery_execution_authorization(*, reconciliation=None, now=None, **overrides):
    reconciliation = reconciliation or recovery_authorization()
    now = now or datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
    values = {
        "authorization_id": "recovery-execution-auth-001",
        "issued_at": now.isoformat(),
        "expires_at": (now + timedelta(minutes=60)).isoformat(),
        "human_actor": reconciliation.human_actor,
        "approval_reference": reconciliation.approval_reference,
        "reconciliation_id": reconciliation.reconciliation_id,
        "original_reservation_key": reconciliation.original_reservation_key,
        "scenario": reconciliation.scenario,
        "arm": reconciliation.arm,
        "role": reconciliation.role,
        "tier": reconciliation.tier,
        "model": reconciliation.model,
        "blinded_input_hash": reconciliation.blinded_input_hash,
        "rubric_hash": reconciliation.rubric_hash,
        "permitted_replacement_count": 1,
        "permitted_repair_count": 1,
        "input_token_limit": 32000,
        "output_token_limit": 4096,
        "service_tier": "default",
        "total_exposure_limit": 30,
        "sol_exposure_limit": 17,
        "terra_exposure_limit": 10,
        "luna_exposure_limit": 4,
        "conservative_exposure_ceiling": 5.3266688,
        "human_spend_ceiling": 6.0,
    }
    values.update(overrides)
    return RecoveryExecutionAuthorization(**values)


class CampaignOfflineProvider:
    provider_id = "offline-campaign"

    def __init__(self, config):
        self.config = config
        self.requests = []
        self.cases = {case["work_item"]["id"]: case for case in load_cases().values()}

    def validate_request_budget(self, request):
        return 100

    def execute(self, request):
        self.requests.append(request)
        work_item = request.input_artifacts.get("work_item", {})
        if request.role_id == "requirements_analyst":
            case = self.cases[work_item["id"]]
            artifacts = {"requirements_readiness": case["readiness"], "sources_of_record": case["sources"]}
        elif request.role_id == "intake_analyst":
            case = self.cases[work_item["id"]]
            intake = valid_intake(case)
            if case["readiness"]["verdict"] != "READY":
                conflict_ref = ref(inputs_for(case), "requirements_readiness", "/conflicts/0")
                intake["classification"] = "NEEDS_CLARIFICATION"
                intake["testability_concerns"] = [{"concern_id": "conflict", "description": "Conflict requires clarification.", "blocking": True, "basis": "UPSTREAM_CONFLICT", "evidence_refs": [conflict_ref]}]
            artifacts = {"qa_intake": intake}
        else:
            artifacts = {"verifier_result": verifier_result()}
        telemetry = ExecutionTelemetry(self.provider_id, self.config.resolve_model(request.model_tier), 1, request.attempt, 10, 5, 0, .001, 0, 4096, 32000, 100)
        return ExecutionResult("success", "offline_campaign_fixture", artifacts, telemetry)


class CampaignInfrastructureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "campaign.db"
        self.coordinator = CampaignCoordinator(self.db)

    def tearDown(self):
        self.coordinator.close()
        self.temp.cleanup()

    def test_seeded_arm_order_and_verifier_blinding(self):
        self.assertEqual(paired_plan(7), paired_plan(7))
        context = blinded_verifier_context(inputs={"qa_intake": {"summary": "x"}}, workflow_context={"workflow_id": "qa-three-tier-demo", "node_id": "adversarial_verify", "input_evidence_manifest": []})
        self.assertNotIn("arm", json.dumps(context).casefold())
        with self.assertRaises(ValueError):
            blinded_verifier_context(inputs={"qa_intake": {"tier": "economy"}}, workflow_context={"workflow_id": "qa-three-tier-demo"})

    def test_expansion_case_and_duplicate_arm_are_refused(self):
        with self.assertRaises(CampaignBudgetExceeded):
            self.coordinator.register_run(run_key="x", case_id="ambiguous-calculator", arm="A", run_kind="paired")
        self.coordinator.register_run(run_key="a", case_id="explicit-calculator", arm="A", run_kind="paired")
        with self.assertRaises(Exception):
            self.coordinator.register_run(run_key="a2", case_id="explicit-calculator", arm="A", run_kind="paired")
        with self.assertRaises(CampaignBudgetExceeded):
            self.coordinator.register_run(run_key="unknown", case_id="unknown-case", arm="A", run_kind="paired")

    def test_reservations_survive_runtime_cleanup_and_enforce_run_caps(self):
        self.coordinator.register_run(run_key="a", case_id="explicit-calculator", arm="A", run_kind="paired")
        for attempt in (1, 2):
            self.coordinator.reserve(run_key="a", role_id="adversarial_verifier", tier="high_reasoning", attempt=attempt)
        with tempfile.TemporaryDirectory(dir=self.temp.name):
            pass
        self.coordinator.close()
        self.coordinator = CampaignCoordinator(self.db)
        self.assertEqual(2, self.coordinator.counts()["total"])
        with self.assertRaises(CampaignBudgetExceeded):
            self.coordinator.reserve(run_key="a", role_id="adversarial_verifier", tier="high_reasoning", attempt=3)

    def test_prepare_failure_rolls_back_reservation(self):
        self.coordinator.register_run(run_key="b", case_id="explicit-calculator", arm="B", run_kind="paired")
        class Delegate:
            authorization = None
            def attempt_descriptor(self, role_id, tier): return {"provider": "offline", "model": {"economy": "gpt-5.6-luna", "standard": "gpt-5.6-terra", "high_reasoning": "gpt-5.6-sol"}[tier]}
            def prepare_request(self, **kwargs): raise RuntimeError("offline prepare failure")
            def execute(self, **kwargs): raise AssertionError("must not dispatch")
        wrapper = CampaignBudgetedDispatchExecutor(Delegate(), self.coordinator, run_key="b", execution_scope=campaign_execution_scope("b", {"intake_analyst"}))
        with self.assertRaises(RuntimeError):
            wrapper.prepare_request(role_id="intake_analyst", task_id="qa_intake", tier="economy", attempt=1, task_context={})
        self.assertEqual(0, self.coordinator.counts()["total"])

    def test_execute_without_prepare_cannot_bypass_reservation(self):
        self.coordinator.register_run(run_key="b", case_id="explicit-calculator", arm="B", run_kind="paired")
        class Delegate:
            authorization = None
            def attempt_descriptor(self, role_id, tier): return {"provider": "offline", "model": {"economy": "gpt-5.6-luna", "standard": "gpt-5.6-terra", "high_reasoning": "gpt-5.6-sol"}[tier]}
            def prepare_request(self, **kwargs): return {}
            def execute(self, **kwargs): raise AssertionError("must not dispatch")
        wrapper = CampaignBudgetedDispatchExecutor(Delegate(), self.coordinator, run_key="b", execution_scope=campaign_execution_scope("b", {"intake_analyst"}))
        with self.assertRaisesRegex(CampaignBudgetExceeded, "lacks a campaign reservation"):
            wrapper.execute(role_id="intake_analyst", task_id="qa_intake", tier="economy", attempt=1)

    def test_prepare_execute_tier_mismatch_cannot_reuse_reservation(self):
        self.coordinator.register_run(run_key="b", case_id="explicit-calculator", arm="B", run_kind="paired")
        class Delegate:
            authorization = None
            def attempt_descriptor(self, role_id, tier): return {"provider": "offline", "model": {"economy": "gpt-5.6-luna", "standard": "gpt-5.6-terra", "high_reasoning": "gpt-5.6-sol"}[tier]}
            def prepare_request(self, **kwargs): return {}
            def execute(self, **kwargs): raise AssertionError("must not dispatch")
        wrapper = CampaignBudgetedDispatchExecutor(Delegate(), self.coordinator, run_key="b", execution_scope=campaign_execution_scope("b", {"intake_analyst"}))
        wrapper.prepare_request(role_id="intake_analyst", task_id="qa_intake", tier="economy", attempt=1)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "lacks a campaign reservation"):
            wrapper.execute(role_id="intake_analyst", task_id="qa_intake", tier="standard", attempt=1)

    def test_all_authorized_run_caps_sum_to_campaign_ceiling(self):
        for case_id in ("explicit-calculator", "conflicting-rounding", "planned-vs-implemented"):
            for arm in ("A", "B"):
                key = f"{case_id}-{arm}"
                self.coordinator.register_run(run_key=key, case_id=case_id, arm=arm, run_kind="paired")
                if arm == "A":
                    for attempt in (1, 2): self.coordinator.reserve(run_key=key, role_id="adversarial_verifier", tier="high_reasoning", attempt=attempt)
                else:
                    for attempt, tier in ((1, "economy"), (2, "standard"), (3, "standard")): self.coordinator.reserve(run_key=key, role_id="intake_analyst", tier=tier, attempt=attempt)
                    for attempt in (1, 2): self.coordinator.reserve(run_key=key, role_id="adversarial_verifier", tier="high_reasoning", attempt=attempt)
        self.coordinator.register_run(run_key="natural", case_id="explicit-calculator", arm="NATURAL", run_kind="natural")
        for attempt, tier in ((1, "standard"), (2, "standard"), (3, "high_reasoning")): self.coordinator.reserve(run_key="natural", role_id="requirements_analyst", tier=tier, attempt=attempt)
        for attempt, tier in ((1, "economy"), (2, "standard"), (3, "standard")): self.coordinator.reserve(run_key="natural", role_id="intake_analyst", tier=tier, attempt=attempt)
        for attempt in (1, 2): self.coordinator.reserve(run_key="natural", role_id="adversarial_verifier", tier="high_reasoning", attempt=attempt)
        self.assertEqual(CAMPAIGN_MAX_CALLS, self.coordinator.counts()["total"])

    def test_cost_preflight_enumerates_legal_mix_and_fails_closed(self):
        pricing = {
            "gpt-5.6-luna": {"input_per_million": 1, "cached_input_per_million": .1, "cache_write_per_million": 1.2, "output_per_million": 4},
            "gpt-5.6-terra": {"input_per_million": 2, "cached_input_per_million": .2, "cache_write_per_million": 2.5, "output_per_million": 12},
            "gpt-5.6-sol": {"input_per_million": 4, "cached_input_per_million": .4, "cache_write_per_million": 5, "output_per_million": 20},
        }
        mix, ceiling, _ = conservative_campaign_ceiling(pricing)
        self.assertEqual(29, mix.total)
        self.assertEqual({"gpt-5.6-luna": 4, "gpt-5.6-terra": 9, "gpt-5.6-sol": 16}, mix.as_dict())
        self.assertGreater(ceiling, 0)
        high_normal = copy.deepcopy(pricing); high_normal["gpt-5.6-luna"]["input_per_million"] = 20
        _, _, high_costs = conservative_campaign_ceiling(high_normal)
        self.assertEqual((32000 * 20 + 4096 * 4) / 1_000_000, high_costs["gpt-5.6-luna"])
        bad = copy.deepcopy(pricing); bad["gpt-5.6-luna"]["cache_write_per_million"] = float("nan")
        with self.assertRaises(ValueError): conservative_campaign_ceiling(bad)

    def test_model_ceiling_is_enforced_independently_of_total(self):
        for index, case_id in enumerate(("explicit-calculator", "conflicting-rounding", "planned-vs-implemented")):
            key = f"b-{index}"
            self.coordinator.register_run(run_key=key, case_id=case_id, arm="B", run_kind="paired")
            self.coordinator.reserve(run_key=key, role_id="intake_analyst", tier="economy", attempt=1)
        self.coordinator.register_run(run_key="natural", case_id="explicit-calculator", arm="NATURAL", run_kind="natural")
        self.coordinator.reserve(run_key="natural", role_id="intake_analyst", tier="economy", attempt=1)
        self.assertEqual(4, self.coordinator.counts()["by_tier"]["economy"])
        with self.assertRaisesRegex(CampaignBudgetExceeded, "model call ceiling"):
            self.coordinator.reserve(run_key="natural", role_id="intake_analyst", tier="economy", attempt=2)


class CampaignRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "campaign.db"
        self.coordinator = CampaignCoordinator(self.db)
        self.coordinator.register_run(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired")
        key = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1)
        self.assertEqual(RECOVERY_ORIGINAL_RESERVATION, key)
        self.coordinator.dispatched(key)
        self.authorization = recovery_authorization()

    def tearDown(self):
        self.coordinator.close()
        self.temp.cleanup()

    def reconcile(self):
        self.coordinator.record_reconciliation(self.authorization)

    def replace_with_base_database(self):
        self.coordinator.close()
        self.db.unlink()
        connection = sqlite3.connect(self.db)
        connection.executescript("CREATE TABLE campaign_runs(run_key TEXT PRIMARY KEY,case_id TEXT NOT NULL,arm TEXT NOT NULL,run_kind TEXT NOT NULL,status TEXT NOT NULL,report_json TEXT); CREATE TABLE call_reservations(reservation_key TEXT PRIMARY KEY,run_key TEXT NOT NULL,role_id TEXT NOT NULL,tier TEXT NOT NULL,attempt INTEGER NOT NULL,status TEXT NOT NULL,estimated_cost REAL);")
        connection.execute("INSERT INTO campaign_runs VALUES('explicit-calculator:A','explicit-calculator','A','paired','PENDING',NULL)")
        connection.execute("INSERT INTO call_reservations VALUES(?,?,?,?,?,?,NULL)", (RECOVERY_ORIGINAL_RESERVATION, "explicit-calculator:A", "adversarial_verifier", "high_reasoning", 1, "DISPATCHED"))
        connection.commit(); connection.close()

    def test_reconciliation_preserves_dispatched_history_and_unknown_observed_cost(self):
        self.reconcile()
        original = self.coordinator.connection.execute("SELECT status,estimated_cost FROM call_reservations WHERE reservation_key=?", (RECOVERY_ORIGINAL_RESERVATION,)).fetchone()
        self.assertEqual("DISPATCHED", original["status"])
        self.assertIsNone(original["estimated_cost"])
        summary = self.coordinator.cost_summary(6.0)
        self.assertIsNone(summary["actual_observed_cost"])
        self.assertFalse(summary["observed_cost_complete"])
        self.assertEqual(RECOVERY_CONSERVATIVE_COST, summary["conservative_unresolved_exposure"])
        self.assertEqual(1, self.coordinator.counts()["total"])
        self.assertEqual(1, self.coordinator.counts()["by_tier"]["high_reasoning"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.coordinator.connection.execute("UPDATE call_reservations SET status='FINALIZED',estimated_cost=0 WHERE reservation_key=?", (RECOVERY_ORIGINAL_RESERVATION,))
        self.coordinator.connection.rollback()

    def test_reconciliation_and_linkage_are_append_only(self):
        self.reconcile()
        with self.assertRaises(CampaignBudgetExceeded):
            self.coordinator.record_reconciliation(self.authorization)
        with self.assertRaises(sqlite3.IntegrityError):
            self.coordinator.connection.execute("UPDATE campaign_reconciliations SET reason='rewritten'")
        self.coordinator.connection.rollback()
        replacement = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.authorization)
        self.coordinator.link_replacement(self.authorization, replacement)
        self.assertNotEqual(RECOVERY_ORIGINAL_RESERVATION, replacement)
        link = self.coordinator.connection.execute("SELECT * FROM campaign_replacement_links").fetchone()
        self.assertEqual(RECOVERY_ORIGINAL_RESERVATION, link["original_reservation_key"])
        self.assertEqual(replacement, link["replacement_reservation_key"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.coordinator.connection.execute("DELETE FROM campaign_replacement_links")
        self.coordinator.connection.rollback()

    def test_only_one_replacement_and_exact_authorization_are_accepted(self):
        self.reconcile()
        replacement = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.authorization)
        self.coordinator.link_replacement(self.authorization, replacement)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "only one"):
            self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.authorization)
        for field, value in (("scenario", "conflicting-rounding"), ("arm", "B"), ("model", "gpt-5.6-terra"), ("tier", "standard"), ("revised_total_limit", 29), ("revised_sol_limit", 16), ("revised_conservative_exposure", 5.0847488), ("human_spend_ceiling", 5.0), ("original_terra_limit", 9), ("original_luna_limit", 3), ("original_conservative_campaign_maximum", 5.0), ("revised_terra_limit", 9), ("revised_luna_limit", 3)):
            values = dict(self.authorization.__dict__); values[field] = value
            with self.assertRaises(CampaignBudgetExceeded, msg=field):
                RecoveryAuthorization(**values).validate()

    def test_recovery_exception_cannot_escape_to_arbitrary_attempts(self):
        self.reconcile()
        replacement = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.authorization)
        self.coordinator.link_replacement(self.authorization, replacement)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "attempt-2 repair"):
            self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=3, recovery_authorization=self.authorization)
        self.coordinator.dispatched(replacement)
        self.coordinator.finalize(replacement, .01)
        repair = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=2, recovery_authorization=self.authorization)
        self.assertTrue(repair.endswith(":2"))
        with self.assertRaises(CampaignBudgetExceeded):
            self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=3, recovery_authorization=self.authorization)

    def test_unresolved_run_cannot_resume_without_separate_recovery_authorization(self):
        self.reconcile()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "automatic paid retry"):
            self.coordinator.resume_or_register(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired")
        state, _ = self.coordinator.resume_or_register(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired", recovery_authorization=self.authorization)
        self.assertEqual("RECOVERY", state)

    def test_restart_preserves_reconciliation_and_blocks_duplicate_replacement(self):
        self.reconcile()
        replacement = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.authorization)
        self.coordinator.link_replacement(self.authorization, replacement)
        self.coordinator.close()
        self.coordinator = CampaignCoordinator(self.db)
        self.assertEqual(RECOVERY_ORIGINAL_RESERVATION, self.coordinator.recovery_summary()["reliability_incidents"][0]["original_reservation_key"])
        with self.assertRaises(CampaignBudgetExceeded):
            self.coordinator.resume_or_register(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired", recovery_authorization=self.authorization)
        self.assertEqual("RESERVED", self.coordinator.connection.execute("SELECT status FROM call_reservations WHERE reservation_key=?", (replacement,)).fetchone()[0])

    def test_dry_run_migration_is_non_mutating_and_apply_is_idempotent_fail_closed(self):
        self.coordinator.close()
        self.db.unlink()
        connection = sqlite3.connect(self.db)
        connection.executescript("CREATE TABLE campaign_runs(run_key TEXT PRIMARY KEY,case_id TEXT NOT NULL,arm TEXT NOT NULL,run_kind TEXT NOT NULL,status TEXT NOT NULL,report_json TEXT); CREATE TABLE call_reservations(reservation_key TEXT PRIMARY KEY,run_key TEXT NOT NULL,role_id TEXT NOT NULL,tier TEXT NOT NULL,attempt INTEGER NOT NULL,status TEXT NOT NULL,estimated_cost REAL);")
        connection.execute("INSERT INTO campaign_runs VALUES('explicit-calculator:A','explicit-calculator','A','paired','PENDING',NULL)")
        connection.execute("INSERT INTO call_reservations VALUES(?,?,?,?,?,?,NULL)", (RECOVERY_ORIGINAL_RESERVATION, "explicit-calculator:A", "adversarial_verifier", "high_reasoning", 1, "DISPATCHED"))
        connection.commit(); connection.close()
        before = self.db.read_bytes()
        plan = recovery_migration_plan(self.db)
        self.assertEqual("READY", plan["status"])
        self.assertEqual(before, self.db.read_bytes())
        apply_recovery_migration(self.db, approval_reference="approved-migration", human_actor="test-human")
        self.assertEqual("ALREADY_APPLIED", recovery_migration_plan(self.db)["status"])
        with self.assertRaises(CampaignBudgetExceeded):
            apply_recovery_migration(self.db, approval_reference="approved-migration", human_actor="test-human")
        self.assertEqual("READY", recovery_limits_migration_plan(self.db)["status"])
        apply_recovery_limits_migration(self.db, approval_reference="approved-limits-migration", human_actor="test-human")
        self.coordinator = CampaignCoordinator(self.db)
        original = self.coordinator.connection.execute("SELECT status FROM call_reservations WHERE reservation_key=?", (RECOVERY_ORIGINAL_RESERVATION,)).fetchone()[0]
        self.assertEqual("DISPATCHED", original)

    def test_partial_or_conflicting_recovery_schema_is_refused(self):
        self.coordinator.close()
        connection = sqlite3.connect(self.db)
        connection.execute("DROP TRIGGER campaign_reconciliations_no_update")
        connection.commit(); connection.close()
        plan = recovery_migration_plan(self.db)
        self.assertEqual("REFUSED", plan["status"])
        with self.assertRaises(CampaignBudgetExceeded):
            self.coordinator = CampaignCoordinator(self.db)
        self.coordinator = SimpleNamespace(close=lambda: None)

    def test_limits_v2_migration_adds_exact_fields_and_preserves_evidence(self):
        self.replace_with_base_database()
        apply_recovery_migration(self.db, approval_reference="v1", human_actor="test-human")
        before = sqlite3.connect(self.db)
        runs_before = before.execute("SELECT * FROM campaign_runs").fetchall()
        reservations_before = before.execute("SELECT * FROM call_reservations").fetchall(); before.close()
        plan = recovery_limits_migration_plan(self.db)
        self.assertEqual("READY", plan["status"])
        self.assertEqual(["original_terra_limit", "original_luna_limit", "original_conservative_campaign_maximum", "revised_terra_limit", "revised_luna_limit"], plan["columns_to_add"])
        apply_recovery_limits_migration(self.db, approval_reference="limits-v2-test", human_actor="test-human")
        self.assertEqual("ALREADY_APPLIED", recovery_limits_migration_plan(self.db)["status"])
        with self.assertRaises(CampaignBudgetExceeded):
            apply_recovery_limits_migration(self.db, approval_reference="limits-v2-test", human_actor="test-human")
        connection = sqlite3.connect(self.db)
        self.assertEqual(runs_before, connection.execute("SELECT * FROM campaign_runs").fetchall())
        self.assertEqual(reservations_before, connection.execute("SELECT * FROM call_reservations").fetchall())
        self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM campaign_reconciliations").fetchone()[0])
        connection.close()
        self.coordinator = CampaignCoordinator(self.db)

    def test_limits_v2_partial_and_conflicting_types_are_refused(self):
        self.coordinator.close()
        # Build isolated v1 databases for schema-conflict mutations.
        for conflict in ("partial", "type", "extra"):
            path = Path(self.temp.name) / f"{conflict}.db"
            connection = sqlite3.connect(path)
            connection.executescript("CREATE TABLE campaign_runs(run_key TEXT PRIMARY KEY,case_id TEXT NOT NULL,arm TEXT NOT NULL,run_kind TEXT NOT NULL,status TEXT NOT NULL,report_json TEXT); CREATE TABLE call_reservations(reservation_key TEXT PRIMARY KEY,run_key TEXT NOT NULL,role_id TEXT NOT NULL,tier TEXT NOT NULL,attempt INTEGER NOT NULL,status TEXT NOT NULL,estimated_cost REAL);")
            connection.commit(); connection.close()
            apply_recovery_migration(path, approval_reference="v1", human_actor="test-human")
            connection = sqlite3.connect(path)
            if conflict == "partial":
                connection.execute("ALTER TABLE campaign_reconciliations ADD COLUMN original_terra_limit INTEGER")
            elif conflict == "type":
                definitions = {"original_terra_limit": "TEXT NOT NULL", "original_luna_limit": "INTEGER NOT NULL", "original_conservative_campaign_maximum": "REAL NOT NULL", "revised_terra_limit": "INTEGER NOT NULL", "revised_luna_limit": "INTEGER NOT NULL"}
                for name, definition in definitions.items(): connection.execute(f"ALTER TABLE campaign_reconciliations ADD COLUMN {name} {definition}")
                connection.execute("INSERT INTO campaign_schema_migrations VALUES(?,?,?,?)", (RECOVERY_LIMITS_MIGRATION_ID, "2026-09-02T00:00:00+00:00", "test", "test-human"))
            else:
                connection.execute("ALTER TABLE campaign_reconciliations ADD COLUMN unexpected TEXT")
            connection.commit(); connection.close()
            self.assertEqual("REFUSED", recovery_limits_migration_plan(path)["status"])
        self.coordinator = SimpleNamespace(close=lambda: None)

    def test_recovery_environment_requires_complete_limits_payload(self):
        complete = dict(self.authorization.__dict__)
        for field in ("original_terra_limit", "original_luna_limit", "original_conservative_campaign_maximum", "revised_terra_limit", "revised_luna_limit"):
            incomplete = dict(complete); incomplete.pop(field)
            with self.assertRaises(CampaignBudgetExceeded, msg=field):
                RecoveryAuthorization.from_environment({RECOVERY_AUTHORIZATION_ENV: json.dumps(incomplete)})
        parsed = RecoveryAuthorization.from_environment({RECOVERY_AUTHORIZATION_ENV: json.dumps(complete)})
        self.assertEqual(self.authorization, parsed)

    def test_recovery_reporting_separates_reliability_from_model_quality(self):
        self.reconcile()
        replacement = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.authorization)
        self.coordinator.link_replacement(self.authorization, replacement)
        report = self.coordinator.recovery_summary()["reliability_incidents"][0]
        self.assertEqual("DISPATCHED", report["original_state"])
        self.assertIsNone(report["model_quality_scored_from"])
        self.coordinator.dispatched(replacement)
        self.coordinator.finalize(replacement, .01)
        report = self.coordinator.recovery_summary()["reliability_incidents"][0]
        self.assertIsNone(report["model_quality_scored_from"])
        self.coordinator.complete_run("explicit-calculator:A", {"bounded": "accepted"})
        report = self.coordinator.recovery_summary()["reliability_incidents"][0]
        self.assertEqual(replacement, report["model_quality_scored_from"])
        self.assertEqual(RECOVERY_CONSERVATIVE_COST, report["conservative_unknown_cost"])

    def test_recovery_environment_is_separate_and_revised_ceiling_is_exact(self):
        env = campaign_env(**{AUTHORIZATION_ENV: "1"})
        check = campaign_preflight(env, campaign_db_path=self.db, run_requested=True, preflight_only=False)
        self.assertFalse(check["execution_authorized"])
        self.assertIn("unresolved dispatched", " ".join(check["execution_errors"]))
        self.reconcile()
        env[RECOVERY_AUTHORIZATION_ENV] = json.dumps(self.authorization.__dict__)
        check = campaign_preflight(env, campaign_db_path=self.db, run_requested=True, preflight_only=False)
        self.assertTrue(check["execution_authorized"])
        self.assertEqual(30, check["recovery_maximum_provider_calls"])
        self.assertEqual(17, check["recovery_maximum_sol_calls"])
        self.assertEqual(RECOVERY_CAMPAIGN_EXPOSURE, check["recovery_conservative_campaign_exposure"])

    def test_replacement_prepare_failure_rolls_back_without_consuming_link(self):
        inputs = {"qa_intake": {"summary": "bounded"}}
        workflow_context = {"workflow_id": "qa-three-tier-demo", "node_id": "adversarial_verify", "input_evidence_manifest": []}
        digest = hashlib.sha256(json.dumps(blinded_verifier_context(inputs=inputs, workflow_context=workflow_context), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.authorization = recovery_authorization(blinded_input_hash=digest)
        self.reconcile()

        class Delegate:
            authorization = None
            def __init__(self, fail): self.fail = fail
            def attempt_descriptor(self, role_id, tier): return {"provider": "offline", "model": self_model}
            def prepare_request(self, **kwargs):
                if self.fail: raise RuntimeError("offline preparation failure")
                return {}
            def execute(self, **kwargs): raise AssertionError("provider dispatch is forbidden in recovery tests")

        kwargs = {"role_id": "adversarial_verifier", "task_id": "adversarial_verify", "tier": "high_reasoning", "attempt": 1, "inputs": inputs, "task_context": {"workflow_context": workflow_context}}
        self_model = self.authorization.model
        execution_authorization = recovery_execution_authorization(reconciliation=self.authorization)
        first = CampaignBudgetedDispatchExecutor(Delegate(True), self.coordinator, run_key="explicit-calculator:A", execution_scope=recovery_execution_scope(execution_authorization), recovery_authorization=self.authorization)
        with self.assertRaises(RuntimeError): first.prepare_request(**kwargs)
        self.assertIsNone(self.coordinator.connection.execute("SELECT 1 FROM campaign_replacement_links").fetchone())
        self.assertEqual("ROLLED_BACK", self.coordinator.connection.execute("SELECT status FROM call_reservations WHERE reservation_key LIKE '%:replacement:%'").fetchone()[0])
        second = CampaignBudgetedDispatchExecutor(Delegate(False), self.coordinator, run_key="explicit-calculator:A", execution_scope=recovery_execution_scope(execution_authorization), recovery_authorization=self.authorization)
        second.prepare_request(**kwargs)
        link = self.coordinator.connection.execute("SELECT replacement_reservation_key FROM campaign_replacement_links").fetchone()[0]
        self.assertTrue(link.endswith(":replacement:2"))

    def test_binding_preview_is_deterministic_and_never_dispatches(self):
        first = recovery_binding_preview()
        second = recovery_binding_preview()
        self.assertEqual(first, second)
        self.assertEqual({"blinded_input_hash", "rubric_hash"}, set(first))
        self.assertTrue(all(len(value) == 64 for value in first.values()))

    def test_recovery_only_executes_exact_arm_and_stops_at_gate(self):
        self.authorization = recovery_authorization(**recovery_binding_preview())
        self.reconcile()
        self.coordinator.close()
        apply_recovery_authorization_migration(self.db, approval_reference="approved-v3", human_actor="test-human")
        now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
        execution_authorization = recovery_execution_authorization(reconciliation=self.authorization, now=now)
        holders = []

        def factory(config):
            provider = CampaignOfflineProvider(config)
            holders.append(provider)
            return provider

        env = campaign_env(**{
            RECOVERY_AUTHORIZATION_ENV: json.dumps(self.authorization.__dict__),
            RECOVERY_EXECUTION_AUTHORIZATION_ENV: json.dumps(execution_authorization.__dict__),
        })
        env.pop(AUTHORIZATION_ENV, None)
        result = run_authorized_recovery(campaign_db_path=self.db, environ=env, provider_factory=factory, now_provider=lambda: now)
        self.assertEqual("RECOVERY_SCOPE_COMPLETE", result["completion_reason"])
        self.assertEqual([("adversarial_verifier", "high_reasoning")], [(request.role_id, request.model_tier) for request in holders[0].requests])
        self.assertEqual("AWAITING_HUMAN", result["run"]["result"]["workflow"]["state"])
        self.assertEqual("pending", result["run"]["result"]["gate"]["status"])
        connection = sqlite3.connect(self.db)
        self.assertEqual([("explicit-calculator:A", "COMPLETED")], connection.execute("SELECT run_key,status FROM campaign_runs").fetchall())
        self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM campaign_runs WHERE arm='B' OR run_kind='natural'").fetchone()[0])
        connection.close()

        with self.assertRaisesRegex(CampaignBudgetExceeded, "consumed|already complete"):
            run_authorized_recovery(campaign_db_path=self.db, environ=env, provider_factory=factory, now_provider=lambda: now)
        self.assertEqual(1, len(holders))
        self.coordinator = CampaignCoordinator(self.db)

    def test_recovery_scope_rejects_alternate_targets_headroom_and_unbound_repair(self):
        self.authorization = recovery_authorization(**recovery_binding_preview())
        self.reconcile()
        execution_authorization = recovery_execution_authorization(reconciliation=self.authorization)
        scope = recovery_execution_scope(execution_authorization)
        allowed = {"run_key": "explicit-calculator:A", "role_id": "adversarial_verifier", "task_id": "adversarial_verify", "tier": "high_reasoning", "model": "gpt-5.6-sol"}
        for changed in (
            {"run_key": "explicit-calculator:B"},
            {"run_key": "planned-vs-implemented:A"},
            {"run_key": "natural"},
            {"role_id": "intake_analyst", "task_id": "qa_intake", "tier": "economy", "model": "gpt-5.6-luna"},
            {"model": "gpt-5.6-terra"},
        ):
            candidate = {**allowed, **changed, "attempt": 1}
            with self.assertRaisesRegex(CampaignBudgetExceeded, "outside the current command"):
                scope.assert_allows(**candidate)

        class Delegate:
            authorization = None
            def attempt_descriptor(self, role_id, tier): return {"provider": "offline", "model": "gpt-5.6-sol"}
            def prepare_request(self, **kwargs): return {}
            def execute(self, **kwargs): raise AssertionError("must not dispatch")

        wrapper = CampaignBudgetedDispatchExecutor(Delegate(), self.coordinator, run_key="explicit-calculator:A", execution_scope=scope, recovery_authorization=self.authorization)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "result-bound repair authorization"):
            wrapper.prepare_request(role_id="adversarial_verifier", task_id="adversarial_verify", tier="high_reasoning", attempt=2, task_context={"repair_context": {"forged": True}})
        self.assertEqual(1, self.coordinator.counts()["total"])

        repair_scope = recovery_execution_scope(execution_authorization)
        identity = repair_scope.assert_allows(**allowed, attempt=1)
        repair_scope.record_dispatch(identity)
        repair_scope.authorize_repair(identity)
        self.assertEqual((*identity[:-1], 2), repair_scope.assert_allows(**allowed, attempt=2))

    def test_historical_out_of_scope_call_remains_auditable_and_accounted(self):
        self.authorization = recovery_authorization(**recovery_binding_preview())
        self.reconcile()
        replacement = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.authorization)
        self.coordinator.link_replacement(self.authorization, replacement)
        self.coordinator.dispatched(replacement)
        self.coordinator.finalize(replacement, .02)
        illicit_repair = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=2, recovery_authorization=self.authorization)
        self.coordinator.dispatched(illicit_repair)
        self.coordinator.finalize(illicit_repair, .004)
        self.coordinator.complete_run("explicit-calculator:A", {"bounded": "accepted"})
        self.coordinator.register_run(run_key="explicit-calculator:B", case_id="explicit-calculator", arm="B", run_kind="paired")
        unintended = self.coordinator.reserve(run_key="explicit-calculator:B", role_id="intake_analyst", tier="economy", attempt=1)
        self.coordinator.dispatched(unintended)
        self.coordinator.finalize(unintended, .003)
        audit = self.coordinator.recovery_scope_audit(self.authorization)
        self.assertEqual({illicit_repair, unintended}, {item["reservation_key"] for item in audit["out_of_scope_executions"]})
        self.assertTrue(all(item["classification"] == "UNAUTHORIZED_SCOPE_EXECUTION" for item in audit["out_of_scope_executions"]))
        self.assertTrue(all(not item["eligible_for_model_quality"] for item in audit["out_of_scope_executions"]))
        self.assertEqual(.027, self.coordinator.cost_summary(6.0)["known_observed_cost"])


class CampaignExecutionBoundaryTests(unittest.TestCase):
    def test_recovery_refuses_simultaneous_campaign_flag(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "campaign.db"
            reconciliation = recovery_authorization()
            now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
            env = campaign_env(**{AUTHORIZATION_ENV: "1", RECOVERY_AUTHORIZATION_ENV: json.dumps(reconciliation.__dict__), RECOVERY_EXECUTION_AUTHORIZATION_ENV: json.dumps(recovery_execution_authorization(reconciliation=reconciliation, now=now).__dict__)})
            check = recovery_execution_preflight(env, db, now=now)
            self.assertFalse(check["recovery_execution_authorized"])
            self.assertIn("cannot compose", " ".join(check["recovery_execution_errors"]))

    def test_recovery_cli_cannot_fall_through_to_campaign_runner(self):
        reconciliation = recovery_authorization()
        env = campaign_env(**{RECOVERY_AUTHORIZATION_ENV: json.dumps(reconciliation.__dict__), RECOVERY_EXECUTION_AUTHORIZATION_ENV: json.dumps(recovery_execution_authorization(reconciliation=reconciliation).__dict__)})
        env.pop(AUTHORIZATION_ENV, None)
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", env, clear=True), patch.object(
            sys, "argv", ["three_tier_evaluation.py", "--run-recovery", "--campaign-db", str(Path(directory) / "campaign.db")]
        ), patch("tools.three_tier_evaluation.run_authorized_recovery", return_value={"completion_reason": "RECOVERY_SCOPE_COMPLETE"}) as recovery_runner, patch(
            "tools.three_tier_evaluation.run_authorized_campaign"
        ) as campaign_runner, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, campaign_main())
            recovery_runner.assert_called_once()
            campaign_runner.assert_not_called()

    def test_normal_campaign_refuses_recovery_authorization_and_flag(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "campaign.db"
            reconciliation = recovery_authorization()
            env = campaign_env(**{AUTHORIZATION_ENV: "1", RECOVERY_AUTHORIZATION_ENV: json.dumps(reconciliation.__dict__), RECOVERY_EXECUTION_AUTHORIZATION_ENV: json.dumps(recovery_execution_authorization(reconciliation=reconciliation).__dict__)})
            with self.assertRaisesRegex(CampaignBudgetExceeded, "normal campaign execution refuses recovery"):
                run_authorized_campaign(campaign_db_path=db, environ=env, provider_factory=lambda config: CampaignOfflineProvider(config))
            self.assertFalse(db.exists())


class RecoveryAuthorizationLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "campaign.db"
        self.now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
        self.reconciliation = recovery_authorization(**recovery_binding_preview())
        coordinator = CampaignCoordinator(self.db)
        coordinator.register_run(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired")
        original = coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1)
        coordinator.dispatched(original)
        coordinator.record_reconciliation(self.reconciliation)
        coordinator.close()
        apply_recovery_authorization_migration(self.db, approval_reference="approved-auth-v3", human_actor="test-human")
        self.coordinator = CampaignCoordinator(self.db)
        self.authorization = recovery_execution_authorization(reconciliation=self.reconciliation, now=self.now)

    def tearDown(self):
        self.coordinator.close()
        self.temp.cleanup()

    def env(self, authorization=None, **overrides):
        authorization = authorization or self.authorization
        env = campaign_env(**{
            RECOVERY_AUTHORIZATION_ENV: json.dumps(self.reconciliation.__dict__),
            RECOVERY_EXECUTION_AUTHORIZATION_ENV: json.dumps(authorization.__dict__),
        })
        env.pop(AUTHORIZATION_ENV, None)
        env.update(overrides)
        return env

    def test_strict_timestamp_and_lifetime_validation(self):
        base = dict(self.authorization.__dict__)
        for missing in ("issued_at", "expires_at"):
            payload = dict(base); payload.pop(missing)
            with self.assertRaisesRegex(CampaignBudgetExceeded, "exact JSON"):
                RecoveryExecutionAuthorization.from_environment({RECOVERY_EXECUTION_AUTHORIZATION_ENV: json.dumps(payload)}, now=self.now)
        extra = dict(base, unexpected=True)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "exact JSON"):
            RecoveryExecutionAuthorization.from_environment({RECOVERY_EXECUTION_AUTHORIZATION_ENV: json.dumps(extra)}, now=self.now)
        cases = (
            ({"expires_at": self.now.isoformat()}, "expired|after issued"),
            ({"expires_at": (self.now + timedelta(minutes=60, microseconds=1)).isoformat()}, "exceeds 60 minutes"),
            ({"issued_at": (self.now + timedelta(seconds=31)).isoformat(), "expires_at": (self.now + timedelta(minutes=30)).isoformat()}, "future"),
            ({"issued_at": self.now.replace(tzinfo=None).isoformat()}, "timezone-aware UTC"),
            ({"issued_at": self.now.astimezone(timezone(timedelta(hours=1))).isoformat()}, "timezone-aware UTC"),
        )
        for overrides, message in cases:
            with self.assertRaisesRegex(CampaignBudgetExceeded, message):
                recovery_execution_authorization(reconciliation=self.reconciliation, now=self.now, **overrides).validate(now=self.now)
        recovery_execution_authorization(reconciliation=self.reconciliation, now=self.now).validate(now=self.now)
        recovery_execution_authorization(reconciliation=self.reconciliation, now=self.now, issued_at=(self.now + timedelta(seconds=30)).isoformat(), expires_at=(self.now + timedelta(minutes=60)).isoformat()).validate(now=self.now)

    def test_migration_dry_run_is_additive_idempotent_and_non_mutating(self):
        candidate = Path(self.temp.name) / "candidate.db"
        coordinator = CampaignCoordinator(candidate)
        coordinator.register_run(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired")
        original = coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1)
        coordinator.dispatched(original)
        coordinator.record_reconciliation(self.reconciliation)
        coordinator.close()
        before = candidate.read_bytes()
        plan = recovery_authorization_migration_plan(candidate)
        self.assertEqual("READY", plan["status"])
        self.assertEqual({"campaign_runs": 1, "call_reservations": 1, "campaign_reconciliations": 1, "campaign_replacement_links": 0}, plan["preserved_rows"])
        self.assertEqual(before, candidate.read_bytes())
        apply_recovery_authorization_migration(candidate, approval_reference="approved-v3", human_actor="test-human")
        self.assertEqual("ALREADY_APPLIED", recovery_authorization_migration_plan(candidate)["status"])
        with self.assertRaises(CampaignBudgetExceeded):
            apply_recovery_authorization_migration(candidate, approval_reference="again", human_actor="test-human")
        connection = sqlite3.connect(candidate)
        self.assertEqual("DISPATCHED", connection.execute("SELECT status FROM call_reservations WHERE reservation_key=?", (RECOVERY_ORIGINAL_RESERVATION,)).fetchone()[0])
        self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM campaign_reconciliations").fetchone()[0])
        connection.execute("DROP TRIGGER recovery_execution_authorizations_no_update")
        connection.execute("CREATE TRIGGER recovery_execution_authorizations_no_update BEFORE UPDATE ON recovery_execution_authorizations BEGIN SELECT 1; END")
        connection.commit()
        connection.close()
        self.assertEqual("REFUSED", recovery_authorization_migration_plan(candidate)["status"])

    def test_partial_authorization_migration_is_refused(self):
        candidate = Path(self.temp.name) / "partial-v3.db"
        coordinator = CampaignCoordinator(candidate)
        coordinator.close()
        connection = sqlite3.connect(candidate)
        connection.execute("CREATE TABLE recovery_execution_authorizations(authorization_id TEXT PRIMARY KEY)")
        connection.commit(); connection.close()
        plan = recovery_authorization_migration_plan(candidate)
        self.assertEqual("REFUSED", plan["status"])
        self.assertFalse(plan["would_modify"])

    def test_revocation_is_append_only_and_survives_restart(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        self.coordinator.revoke_execution_authorization(self.authorization.authorization_id, actor="test-human", reference_or_reason="withdrawn", occurred_at=self.now.isoformat(), now=self.now)
        self.assertEqual("REVOKED", self.coordinator.execution_authorization_status(self.authorization, now=self.now))
        self.coordinator.close(); self.coordinator = CampaignCoordinator(self.db)
        self.assertEqual("REVOKED", self.coordinator.execution_authorization_status(self.authorization, now=self.now))
        with self.assertRaisesRegex(CampaignBudgetExceeded, "revoked"):
            self.coordinator.require_active_execution_authorization(self.authorization, now=self.now)

    def test_preparation_or_reservation_without_dispatch_does_not_consume(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        candidate = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.reconciliation)
        self.coordinator.rollback(candidate)
        self.assertEqual("ACTIVE", self.coordinator.execution_authorization_status(self.authorization, now=self.now))

    def test_successful_preparation_link_without_dispatch_is_restart_resumable(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        candidate = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.reconciliation)
        self.coordinator.link_replacement(self.reconciliation, candidate)
        self.coordinator.close(); self.coordinator = CampaignCoordinator(self.db)
        state, _ = self.coordinator.resume_or_register(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired", recovery_authorization=self.reconciliation, execution_authorization=self.authorization, now=self.now)
        self.assertEqual("RECOVERY", state)
        reused = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.reconciliation, execution_authorization=self.authorization, now=self.now)
        self.assertEqual(candidate, reused)
        self.assertEqual("ACTIVE", self.coordinator.execution_authorization_status(self.authorization, now=self.now))
        self.assertEqual(1, self.coordinator.connection.execute("SELECT COUNT(*) FROM campaign_replacement_links").fetchone()[0])

    def test_dispatch_consumes_atomically_and_replay_fails_after_restart(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        candidate = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.reconciliation)
        self.coordinator.link_replacement(self.reconciliation, candidate)
        self.coordinator.consume_and_dispatch(candidate, self.authorization, now=self.now)
        self.assertEqual("CONSUMED", self.coordinator.execution_authorization_status(self.authorization, now=self.now))
        self.coordinator.close(); self.coordinator = CampaignCoordinator(self.db)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "consumed"):
            self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        copied = RecoveryExecutionAuthorization(**dict(self.authorization.__dict__))
        with self.assertRaisesRegex(CampaignBudgetExceeded, "consumed"):
            self.coordinator.register_execution_authorization(copied, self.reconciliation, now=self.now)
        self.assertEqual("DISPATCHED", self.coordinator.connection.execute("SELECT status FROM call_reservations WHERE reservation_key=?", (candidate,)).fetchone()[0])

    def test_expired_revoked_consumed_and_missing_permission_fail_preflight_despite_headroom(self):
        missing = self.env(); missing.pop(RECOVERY_EXECUTION_AUTHORIZATION_ENV)
        self.assertFalse(recovery_execution_preflight(missing, self.db, now=self.now)["recovery_execution_authorized"])
        expired = recovery_execution_authorization(reconciliation=self.reconciliation, now=self.now, issued_at=(self.now - timedelta(minutes=60)).isoformat(), expires_at=self.now.isoformat())
        self.assertFalse(recovery_execution_preflight(self.env(expired), self.db, now=self.now)["recovery_execution_authorized"])
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        self.coordinator.revoke_execution_authorization(self.authorization.authorization_id, actor="test-human", reference_or_reason="stop", occurred_at=self.now.isoformat(), now=self.now)
        revoked = recovery_execution_preflight(self.env(), self.db, now=self.now)
        self.assertFalse(revoked["recovery_execution_authorized"])
        self.assertIn("revoked", " ".join(revoked["recovery_execution_errors"]))

    def test_result_bound_repair_has_separate_single_use_persistence(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        replacement = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.reconciliation)
        self.coordinator.link_replacement(self.reconciliation, replacement)
        self.coordinator.consume_and_dispatch(replacement, self.authorization, now=self.now)
        self.coordinator.finalize(replacement, .01)
        repair_identity = f"{self.authorization.authorization_id}:attempt:2"
        self.coordinator.grant_repair(self.authorization, source_reservation_key=replacement, repair_identity=repair_identity, reason="schema_validation_failed", now=self.now)
        repair = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=2, recovery_authorization=self.reconciliation)
        self.coordinator.consume_repair_and_dispatch(repair, self.authorization, repair_identity=repair_identity, now=self.now)
        self.coordinator.close(); self.coordinator = CampaignCoordinator(self.db)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "unused result-bound"):
            self.coordinator.consume_repair_and_dispatch(repair, self.authorization, repair_identity=repair_identity, now=self.now)
        self.assertEqual("CONSUMED", self.coordinator.execution_authorization_status(self.authorization, now=self.now))

    def test_unused_repair_grant_can_be_revoked_before_dispatch(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        replacement = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.reconciliation)
        self.coordinator.link_replacement(self.reconciliation, replacement)
        self.coordinator.consume_and_dispatch(replacement, self.authorization, now=self.now)
        self.coordinator.finalize(replacement, .01)
        repair_identity = f"{self.authorization.authorization_id}:attempt:2"
        self.coordinator.grant_repair(self.authorization, source_reservation_key=replacement, repair_identity=repair_identity, reason="schema_validation_failed", now=self.now)
        self.coordinator.revoke_execution_authorization(self.authorization.authorization_id, actor="test-human", reference_or_reason="stop repair", occurred_at=self.now.isoformat(), now=self.now)
        repair = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=2, recovery_authorization=self.reconciliation)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "unused result-bound"):
            self.coordinator.consume_repair_and_dispatch(repair, self.authorization, repair_identity=repair_identity, now=self.now)
        self.assertEqual("RESERVED", self.coordinator.connection.execute("SELECT status FROM call_reservations WHERE reservation_key=?", (repair,)).fetchone()[0])

class CampaignGateDispositionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "campaign.db"
        coordinator = CampaignCoordinator(self.db)
        coordinator.register_run(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired")
        report = {
            "scenario": "explicit-calculator", "unblinded_arm": "A",
            "result": {
                "workflow": {"state": "AWAITING_HUMAN", "current_node": "qa_signoff", "run_id": "runtime-1"},
                "gate": {
                    "gate_id": "gate-1", "gate_type": "qa_signoff", "status": "pending",
                    "evidence": {
                        "verifier_result": {"artifact_id": "artifact-1", "content_hash": "a" * 64},
                        "qa_intake": {"artifact_id": "artifact-2", "content_hash": "b" * 64},
                    },
                },
                "adversarial_verifier": {"verdict": "INSUFFICIENT_EVIDENCE", "concerns": ["missing evidence"]},
            },
        }
        coordinator.complete_run("explicit-calculator:A", report)
        coordinator.register_run(run_key="explicit-calculator:B", case_id="explicit-calculator", arm="B", run_kind="paired")
        arm_b = coordinator.reserve(run_key="explicit-calculator:B", role_id="intake_analyst", tier="economy", attempt=1)
        coordinator.dispatched(arm_b); coordinator.finalize(arm_b, .003)
        coordinator.close()
        apply_recovery_authorization_migration(self.db, approval_reference="auth-v3", human_actor="test-human")
        self.pre_v4 = self.db.read_bytes()
        apply_gate_disposition_migration(self.db, approval_reference="gate-v4", human_actor="test-human")
        self.coordinator = CampaignCoordinator(self.db)
        self.original_report = self.coordinator.connection.execute("SELECT report_json FROM campaign_runs WHERE run_key='explicit-calculator:A'").fetchone()[0]

    def tearDown(self):
        self.coordinator.close()
        self.temp.cleanup()

    def disposition(self, **overrides):
        value = {
            **self.coordinator.gate_disposition_binding("explicit-calculator:A"),
            "human_actor": "test-human", "decision": "NEEDS_REWORK", "rationale": "Verifier evidence is insufficient.",
            "decision_reference": "human-gate-1", "decided_at": "2026-09-04T12:00:00+00:00",
        }
        value.update(overrides)
        return CampaignGateDisposition(**value)

    def test_migration_is_explicit_additive_idempotent_and_exact(self):
        candidate = Path(self.temp.name) / "candidate.db"
        candidate.write_bytes(self.pre_v4)
        before = candidate.read_bytes()
        plan = gate_disposition_migration_plan(candidate)
        self.assertEqual("READY", plan["status"])
        self.assertEqual(before, candidate.read_bytes())
        apply_gate_disposition_migration(candidate, approval_reference="approved", human_actor="test-human")
        self.assertEqual("ALREADY_APPLIED", gate_disposition_migration_plan(candidate)["status"])
        with self.assertRaises(CampaignBudgetExceeded):
            apply_gate_disposition_migration(candidate, approval_reference="again", human_actor="test-human")
        connection = sqlite3.connect(candidate)
        connection.execute("DROP TRIGGER campaign_gate_dispositions_no_update")
        connection.execute("CREATE TRIGGER campaign_gate_dispositions_no_update BEFORE UPDATE ON campaign_gate_dispositions BEGIN SELECT 1; END")
        connection.commit(); connection.close()
        self.assertEqual("REFUSED", gate_disposition_migration_plan(candidate)["status"])

    def test_valid_disposition_is_append_only_survives_restart_and_preserves_report(self):
        disposition = self.disposition()
        self.coordinator.record_gate_disposition(disposition)
        self.assertEqual(self.original_report, self.coordinator.connection.execute("SELECT report_json FROM campaign_runs WHERE run_key='explicit-calculator:A'").fetchone()[0])
        state = self.coordinator.effective_gate_state("explicit-calculator:A")
        self.assertEqual(("pending", "AWAITING_HUMAN"), (state["historical_snapshot"]["gate_status"], state["historical_snapshot"]["workflow_state"]))
        self.assertEqual(("NEEDS_REWORK", "REWORK_REQUIRED"), (state["human_disposition"]["decision"], state["effective_workflow_state"]))
        self.assertFalse(state["rework_execution_authorized"] or state["provider_execution_authorized"])
        self.coordinator.close(); self.coordinator = CampaignCoordinator(self.db)
        self.assertEqual("NEEDS_REWORK", self.coordinator.effective_gate_state("explicit-calculator:A")["human_disposition"]["decision"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.coordinator.connection.execute("UPDATE campaign_gate_dispositions SET decision='APPROVE'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.coordinator.connection.execute("DELETE FROM campaign_gate_dispositions")

    def test_duplicate_and_conflicting_dispositions_are_rejected(self):
        self.coordinator.record_gate_disposition(self.disposition())
        for item in (self.disposition(), self.disposition(decision="REJECT", decision_reference="human-gate-2")):
            with self.assertRaisesRegex(CampaignBudgetExceeded, "append-only"):
                self.coordinator.record_gate_disposition(item)

    def test_missing_or_invalid_identity_and_human_fields_are_rejected(self):
        payload = dict(self.disposition().__dict__)
        payload.pop("gate_id")
        with self.assertRaisesRegex(CampaignBudgetExceeded, "exact JSON"):
            CampaignGateDisposition.from_environment({GATE_DISPOSITION_ENV: json.dumps(payload)})
        for name in ("human_actor", "decision_reference", "rationale"):
            with self.assertRaises(CampaignBudgetExceeded):
                self.disposition(**{name: ""}).validate()
        for timestamp in ("2026-09-04T12:00:00", "2026-09-04T13:00:00+01:00"):
            with self.assertRaisesRegex(CampaignBudgetExceeded, "UTC"):
                self.disposition(decided_at=timestamp).validate()

    def test_wrong_gate_arm_scenario_and_evidence_bindings_fail_closed(self):
        cases = ({"gate_id": "wrong"}, {"arm": "B"}, {"scenario": "other"}, {"gate_evidence_hash": "0" * 64}, {"verifier_snapshot_hash": "0" * 64})
        for overrides in cases:
            with self.assertRaisesRegex(CampaignBudgetExceeded, "does not match"):
                self.coordinator.record_gate_disposition(self.disposition(**overrides))

    def test_stale_snapshot_binding_is_rejected(self):
        disposition = self.disposition()
        changed = json.loads(self.original_report)
        changed["result"]["adversarial_verifier"]["concerns"].append("new evidence")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
            self.coordinator.connection.execute("UPDATE campaign_runs SET report_json=? WHERE run_key='explicit-calculator:A'", (json.dumps(changed, sort_keys=True),))
        self.coordinator.connection.rollback()
        self.coordinator.connection.execute("DROP TRIGGER campaign_runs_report_json_immutable")
        self.coordinator.connection.execute("UPDATE campaign_runs SET report_json=? WHERE run_key='explicit-calculator:A'", (json.dumps(changed, sort_keys=True),))
        self.coordinator.connection.commit()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "migration"):
            self.coordinator.record_gate_disposition(disposition)

    def test_effective_state_rejects_post_decision_snapshot_corruption(self):
        self.coordinator.record_gate_disposition(self.disposition())
        changed = json.loads(self.original_report)
        changed["result"]["adversarial_verifier"]["concerns"].append("post-decision rewrite")
        self.coordinator.connection.execute("DROP TRIGGER campaign_runs_report_json_immutable")
        self.coordinator.connection.execute("UPDATE campaign_runs SET report_json=? WHERE run_key='explicit-calculator:A'", (json.dumps(changed, sort_keys=True),))
        self.coordinator.connection.commit()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "stale or conflicts"):
            self.coordinator.effective_gate_state("explicit-calculator:A")

    def test_effective_state_rejects_changed_gate_id_after_trigger_bypass(self):
        self.coordinator.record_gate_disposition(self.disposition())
        changed = json.loads(self.original_report)
        changed["result"]["gate"]["gate_id"] = "different-gate"
        self.coordinator.connection.execute("DROP TRIGGER campaign_runs_report_json_immutable")
        self.coordinator.connection.execute("UPDATE campaign_runs SET report_json=? WHERE run_key='explicit-calculator:A'", (json.dumps(changed, sort_keys=True),))
        self.coordinator.connection.commit()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "stale or conflicts"):
            self.coordinator.effective_gate_state("explicit-calculator:A")

    def test_disposition_does_not_authorize_or_execute_any_work(self):
        before_reservations = self.coordinator.connection.execute("SELECT reservation_key,status,estimated_cost FROM call_reservations ORDER BY reservation_key").fetchall()
        before_auth = self.coordinator.connection.execute("SELECT COUNT(*) FROM recovery_execution_authorizations").fetchone()[0]
        self.coordinator.record_gate_disposition(self.disposition())
        after_reservations = self.coordinator.connection.execute("SELECT reservation_key,status,estimated_cost FROM call_reservations ORDER BY reservation_key").fetchall()
        self.assertEqual(before_reservations, after_reservations)
        self.assertEqual(before_auth, self.coordinator.connection.execute("SELECT COUNT(*) FROM recovery_execution_authorizations").fetchone()[0])
        self.assertEqual("PENDING", self.coordinator.connection.execute("SELECT status FROM campaign_runs WHERE run_key='explicit-calculator:B'").fetchone()[0])
        self.assertEqual("COMPLETED", self.coordinator.connection.execute("SELECT status FROM campaign_runs WHERE run_key='explicit-calculator:A'").fetchone()[0])


class CampaignExecutionBoundaryTestsContinued(unittest.TestCase):
    def test_preflight_requires_explicit_default_service_tier(self):
        for value in (None, "", "auto", "priority", "flex", "ultrafast"):
            env = campaign_env()
            if value is None:
                env.pop("AQP_OPENAI_SERVICE_TIER")
            else:
                env["AQP_OPENAI_SERVICE_TIER"] = value
            check = campaign_preflight(env)
            self.assertFalse(check["standard_pricing_guaranteed"])
            self.assertFalse(check["safety_budgets_enforced"])
            self.assertFalse(check["execution_authorized"])
        check = campaign_preflight(campaign_env())
        self.assertEqual(("default", "default", True), (check["configured_service_tier"], check["effective_service_tier"], check["standard_pricing_guaranteed"]))

    def test_run_requires_flag_db_pricing_and_spend(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "campaign.db"
            base = campaign_env()
            missing_flag = campaign_preflight(base, campaign_db_path=db, run_requested=True, preflight_only=False)
            self.assertFalse(missing_flag["execution_authorized"])
            self.assertNotIn("OPENAI_API_KEY", json.dumps(missing_flag))
            enabled = campaign_env(**{AUTHORIZATION_ENV: "1"})
            self.assertTrue(campaign_preflight(enabled, campaign_db_path=db, run_requested=True, preflight_only=False)["execution_authorized"])
            self.assertFalse(campaign_preflight(enabled, campaign_db_path=None, run_requested=True, preflight_only=False)["execution_authorized"])
            no_pricing = dict(enabled); no_pricing.pop("AQP_OPENAI_PRICING_JSON")
            self.assertFalse(campaign_preflight(no_pricing, campaign_db_path=db, run_requested=True, preflight_only=False)["execution_authorized"])
            no_spend = dict(enabled); no_spend.pop(SPEND_AUTHORIZATION_ENV)
            self.assertFalse(campaign_preflight(no_spend, campaign_db_path=db, run_requested=True, preflight_only=False)["execution_authorized"])
            low_spend = dict(enabled); low_spend[SPEND_AUTHORIZATION_ENV] = "5.00"
            low = campaign_preflight(low_spend, campaign_db_path=db, run_requested=True, preflight_only=False)
            self.assertFalse(low["execution_authorized"])
            self.assertIn("exceeds authorized", " ".join(low["execution_errors"]))

    def test_api_key_and_false_like_flags_never_authorize(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "campaign.db"
            for value in (None, "", "0", "false", "true", "yes", "enabled"):
                env = campaign_env()
                if value is not None:
                    env[AUTHORIZATION_ENV] = value
                check = campaign_preflight(env, campaign_db_path=db, run_requested=True, preflight_only=False)
                self.assertFalse(check["execution_authorized"])

    def test_preflight_only_never_authorizes_even_when_flag_is_enabled(self):
        with tempfile.TemporaryDirectory() as directory:
            check = campaign_preflight(campaign_env(**{AUTHORIZATION_ENV: "1"}), campaign_db_path=Path(directory) / "campaign.db", run_requested=False, preflight_only=True)
            self.assertFalse(check["execution_authorized"])
            with self.assertRaises(CampaignBudgetExceeded):
                require_campaign_execution(check)

    def test_preflight_only_cli_does_not_enter_runner(self):
        env = campaign_env(**{AUTHORIZATION_ENV: "1"})
        with patch.dict("os.environ", env, clear=True), patch.object(sys, "argv", ["three_tier_evaluation.py", "--preflight-only"]), patch("tools.three_tier_evaluation.run_authorized_campaign") as runner, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, campaign_main())
            runner.assert_not_called()

    def test_fixed_campaign_runs_with_offline_provider_and_persists_sanitized_accounting(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "persistent-campaign.db"
            holder = {}
            def factory(config):
                holder["provider"] = CampaignOfflineProvider(config)
                return holder["provider"]
            result = run_authorized_campaign(campaign_db_path=db, environ=campaign_env(**{AUTHORIZATION_ENV: "1"}), provider_factory=factory)
            self.assertEqual(7, len(result["runs"]))
            self.assertEqual({"explicit-calculator", "conflicting-rounding", "planned-vs-implemented"}, {item["scenario"] for item in result["runs"]})
            self.assertTrue(all("raw_output" not in json.dumps(item) for item in result["runs"]))
            self.assertTrue(all(request.authorization_context["actions_permitted"] is False for request in holder["provider"].requests))
            self.assertEqual("default", holder["provider"].config.service_tier)
            self.assertTrue(db.exists())
            reopened = CampaignCoordinator(db)
            try:
                self.assertEqual(len(holder["provider"].requests), reopened.counts()["total"])
                self.assertTrue(reopened.cost_summary(6.0)["observed_cost_complete"])
                with self.assertRaises(Exception):
                    reopened.register_run(run_key="duplicate", case_id="explicit-calculator", arm="A", run_kind="paired")
            finally:
                reopened.close()
            resumed = {}
            def resumed_factory(config):
                resumed["provider"] = CampaignOfflineProvider(config)
                return resumed["provider"]
            second = run_authorized_campaign(campaign_db_path=db, environ=campaign_env(**{AUTHORIZATION_ENV: "1"}), provider_factory=resumed_factory)
            self.assertEqual(7, len(second["runs"]))
            self.assertEqual([], resumed["provider"].requests)
            self.assertEqual(result["campaign"], second["campaign"])

    def test_dispatch_guard_rollback_prevents_late_flag_bypass(self):
        with tempfile.TemporaryDirectory() as directory:
            coordinator = CampaignCoordinator(Path(directory) / "campaign.db")
            coordinator.register_run(run_key="b", case_id="explicit-calculator", arm="B", run_kind="paired")
            class Delegate:
                authorization = None
                calls = 0
                def attempt_descriptor(self, role_id, tier): return {"provider": "offline", "model": {"economy": "gpt-5.6-luna", "standard": "gpt-5.6-terra", "high_reasoning": "gpt-5.6-sol"}[tier]}
                def prepare_request(self, **kwargs): return {}
                def execute(self, **kwargs): self.calls += 1; return {"telemetry": {"estimated_cost": .01}}
            delegate = Delegate()
            wrapper = CampaignBudgetedDispatchExecutor(delegate, coordinator, run_key="b", execution_scope=campaign_execution_scope("b", {"intake_analyst"}), execution_guard=lambda: (_ for _ in ()).throw(CampaignBudgetExceeded("authorization revoked")))
            kwargs = {"role_id": "intake_analyst", "task_id": "qa_intake", "tier": "economy", "attempt": 1}
            wrapper.prepare_request(**kwargs)
            with self.assertRaisesRegex(CampaignBudgetExceeded, "revoked"):
                wrapper.execute(**kwargs)
            self.assertEqual((0, 0), (delegate.calls, coordinator.counts()["total"]))
            coordinator.close()


class EvaluationMetricsTests(unittest.TestCase):
    def test_metrics_use_gold_rubric_not_text_similarity(self):
        case = load_cases()["explicit-calculator"]
        inputs = inputs_for(case)
        artifact = valid_intake(case)
        artifact["test_plan"] = artifact["test_plan"][:1]
        result = evaluate_qa_intake(intake=artifact, inputs=inputs, manifest=manifest_for(inputs), rubric=case["rubric"], verifier={"verdict": "SUPPORTED_WITH_CONCERNS", "concerns": [{"description": "missing", "critical": True}]}, telemetry={"attempts": [{"input_tokens": 10, "output_tokens": 2, "latency_ms": 5, "estimated_cost": .01, "repair_attempted": 0, "final_task_outcome": "success"}]})
        self.assertEqual(.5, result["critical_coverage_retention"])
        self.assertEqual(["divide-zero"], result["critical_omissions"])
        self.assertEqual(1, result["verifier_critical_concerns"])
        self.assertEqual(.01, result["estimated_cost"])

    def test_gold_labels_without_evidence_and_assertions_do_not_score(self):
        case = load_cases()["explicit-calculator"]
        inputs = inputs_for(case)
        artifact = valid_intake(case)
        for item in artifact["test_plan"]:
            item["description"] = "nonsense"
            item["expected_result"] = "nonsense"
        result = evaluate_qa_intake(intake=artifact, inputs=inputs, manifest=manifest_for(inputs), rubric=case["rubric"])
        self.assertEqual(0.0, result["critical_coverage_retention"])
        self.assertEqual(["arithmetic", "divide-zero"], result["critical_omissions"])

    def test_missing_cost_is_incomplete_not_zero(self):
        case = load_cases()["explicit-calculator"]
        inputs = inputs_for(case)
        result = evaluate_qa_intake(intake=valid_intake(case), inputs=inputs, manifest=manifest_for(inputs), rubric=case["rubric"], telemetry={"attempts": [{"input_tokens": 1, "output_tokens": 1, "latency_ms": 1}]})
        self.assertFalse(result["cost_telemetry_complete"])
        self.assertIsNone(result["estimated_cost"])


class CoverageMatchingTests(unittest.TestCase):
    """Issue #40: coverage is evidence + assertions + one item per scenario, never the free-form test_area label."""

    def score(self, case_id, items):
        case = load_cases()[case_id]
        inputs = inputs_for(case)
        artifact = valid_intake(case)
        template = artifact["test_plan"][0]
        plan = []
        for number, (pointer, text, *rest) in enumerate(items):
            artifact_type = rest[0] if rest else "work_item"
            entry = {**template, "test_id": f"t-{number}", "test_area": f"free wording {number}", "description": text, "expected_result": "Observed.", "evidence_refs": [ref(inputs, artifact_type, pointer)]}
            if len(rest) > 1:
                entry["evidence_refs"] = [ref(inputs, kind, where) for kind, where in rest[1]]
            plan.append(entry)
        artifact["test_plan"] = plan
        return evaluate_qa_intake(intake=artifact, inputs=inputs, manifest=manifest_for(inputs), rubric=case["rubric"])

    def pagination(self, items):
        return self.score("pagination-boundary", items)

    def test_wording_differing_from_gold_ids_still_covers(self):
        result = self.score("explicit-calculator", [("/objective", "Check arithmetic results."), ("/requirements/0", "Dividing by zero returns DIVIDE_BY_ZERO.")])
        self.assertEqual(1.0, result["critical_coverage_retention"])
        self.assertEqual({"arithmetic", "divide-zero"}, set(result["coverage_matches"]))
        self.assertEqual("free wording 1", result["coverage_matches"]["divide-zero"]["test_area"])

    def test_gold_label_with_wrong_evidence_ref_does_not_score(self):
        case = load_cases()["explicit-calculator"]
        inputs = inputs_for(case)
        artifact = valid_intake(case)
        artifact["test_plan"] = artifact["test_plan"][:1]
        artifact["test_plan"][0]["evidence_refs"] = [ref(inputs, "work_item", "/requirements/1")]
        self.assertEqual("arithmetic", artifact["test_plan"][0]["test_area"])
        self.assertIn("arithmetic", artifact["test_plan"][0]["expected_result"].casefold())
        result = evaluate_qa_intake(intake=artifact, inputs=inputs, manifest=manifest_for(inputs), rubric=case["rubric"])
        self.assertIn("arithmetic", result["critical_omissions"])

    def test_scenario_without_required_assertions_never_covers(self):
        case = copy.deepcopy(load_cases()["explicit-calculator"])
        case["rubric"]["critical_scenarios"] = [{"scenario_id": "no-assertions", "artifact_type": "work_item", "pointer": "/objective", "required_assertions": []}]
        self.assertTrue(case["rubric"]["critical_scenarios"])
        inputs = inputs_for(case)
        artifact = valid_intake(load_cases()["explicit-calculator"])
        artifact["test_plan"] = artifact["test_plan"][:1]
        self.assertEqual("/objective", artifact["test_plan"][0]["evidence_refs"][0]["pointer"])
        result = evaluate_qa_intake(intake=artifact, inputs=inputs, manifest=manifest_for(inputs), rubric=case["rubric"])
        self.assertEqual(["no-assertions"], result["critical_omissions"])
        self.assertEqual({}, result["coverage_matches"])

    def test_evidence_without_the_assertion_does_not_score(self):
        result = self.score("explicit-calculator", [("/objective", "Something else entirely."), ("/requirements/0", "Nothing relevant.")])
        self.assertEqual(["arithmetic", "divide-zero"], result["critical_omissions"])
        self.assertEqual({}, result["coverage_matches"])

    def test_test_area_equal_to_another_scenario_id_is_not_used(self):
        case = load_cases()["explicit-calculator"]
        inputs = inputs_for(case)
        artifact = valid_intake(case)
        artifact["test_plan"] = artifact["test_plan"][:1]
        artifact["test_plan"][0]["test_area"] = "divide-zero"
        result = evaluate_qa_intake(intake=artifact, inputs=inputs, manifest=manifest_for(inputs), rubric=case["rubric"])
        self.assertEqual(["divide-zero"], result["critical_omissions"])
        self.assertEqual(["arithmetic"], list(result["coverage_matches"]))

    def test_one_parameterised_item_credits_exactly_one_page_size_scenario(self):
        result = self.pagination([("/requirements/0", "page_size 1, 100 and INVALID_PAGE_SIZE")])
        self.assertEqual(1, sum(1 for name in ("page-size-min", "page-size-max", "page-size-invalid") if name in result["coverage_matches"]))
        self.assertEqual(0.25, result["critical_coverage_retention"])

    def test_three_separate_items_credit_three_scenarios(self):
        result = self.pagination([("/requirements/0", "page_size 1 accepted"), ("/requirements/0", "page_size 100 accepted"), ("/requirements/0", "page_size 101 rejected INVALID_PAGE_SIZE")])
        self.assertEqual({"page-size-min", "page-size-max", "page-size-invalid"}, set(result["coverage_matches"]))
        self.assertEqual(["empty-results"], result["critical_omissions"])

    def test_digit_assertions_match_on_digit_boundaries(self):
        result = self.pagination([("/requirements/0", "page_size 100 accepted"), ("/requirements/0", "page_size 101 rejected / INVALID_PAGE_SIZE"), ("/requirements/0", "page_size 0 rejected / INVALID_PAGE_SIZE")])
        self.assertIn("page-size-min", result["critical_omissions"])
        self.assertNotIn("page-size-max", result["critical_omissions"])

    def test_one_item_citing_many_refs_credits_one_scenario(self):
        refs = [("work_item", "/requirements/0"), ("work_item", "/objective")]
        result = self.pagination([("/requirements/0", "1 100 INVALID_PAGE_SIZE empty", "work_item", refs)])
        self.assertEqual(1, len(result["coverage_matches"]))

    def test_duplicate_items_collapse_to_one_credit(self):
        result = self.pagination([("/requirements/0", "page_size 1 100 INVALID_PAGE_SIZE")] * 5 + [("/requirements/0", "page_size   1   100 INVALID_PAGE_SIZE")])
        self.assertEqual(1, len(result["coverage_matches"]))
        self.assertEqual(0, result["coverage_matches"][next(iter(result["coverage_matches"]))]["item_index"])

    def test_maximum_matching_beats_greedy(self):
        # Item 0 can cover min or max; item 1 only min. Greedy (item 0 -> min) would leave max uncovered.
        result = self.pagination([("/requirements/0", "page_size 1 and 100"), ("/requirements/0", "page_size 1 only")])
        self.assertEqual({"page-size-min", "page-size-max"}, set(result["coverage_matches"]))
        self.assertEqual({0, 1}, {match["item_index"] for match in result["coverage_matches"].values()})

    def test_item_order_does_not_change_the_count(self):
        items = [("/requirements/0", "page_size 1 and 100"), ("/requirements/0", "page_size 1 only"), ("/requirements/0", "INVALID_PAGE_SIZE")]
        counts = {len(self.pagination(order)["coverage_matches"]) for order in (items, items[::-1], [items[1], items[2], items[0]])}
        self.assertEqual({3}, counts)

    def test_offline_fixtures_still_score_fully_on_every_case(self):
        cases = load_cases()
        self.assertEqual(5, len(cases))
        for case in cases.values():
            inputs = inputs_for(case)
            result = evaluate_qa_intake(intake=valid_intake(case), inputs=inputs, manifest=manifest_for(inputs), rubric=case["rubric"])
            self.assertEqual(1.0, result["critical_coverage_retention"], case["case_id"])

    def test_every_required_assertion_must_be_present(self):
        case = copy.deepcopy(load_cases()["explicit-calculator"])
        case["rubric"]["critical_scenarios"] = [{"scenario_id": "both", "artifact_type": "work_item", "pointer": "/objective", "required_assertions": ["arithmetic", "42"]}]
        inputs = inputs_for(case)
        results = {}
        for label, text in (("one", "arithmetic only"), ("both", "arithmetic gives 42"), ("embedded", "arithmetic gives 142")):
            artifact = valid_intake(load_cases()["explicit-calculator"])
            artifact["test_plan"] = [{**artifact["test_plan"][0], "description": text, "expected_result": "Observed."}]
            results[label] = evaluate_qa_intake(intake=artifact, inputs=inputs, manifest=manifest_for(inputs), rubric=case["rubric"])["critical_coverage_retention"]
        self.assertEqual({"one": 0.0, "both": 1.0, "embedded": 0.0}, results)

    def test_coverage_method_is_recorded_and_matches_are_bounded_and_redacted(self):
        result = self.score("explicit-calculator", [("/objective", "arithmetic")])
        self.assertEqual("evidence-assertion-one-to-one/v2", result["coverage_method"])
        self.assertEqual({"item_index": 0, "test_id": "t-0", "test_area": "free wording 0"}, result["coverage_matches"]["arithmetic"])
        secret = "sk-abcdefghijkl123456"
        result["coverage_matches"]["arithmetic"]["test_id"] = secret + " " + "x" * 5000
        bounded = bounded_evaluation(result)
        self.assertNotIn(secret, json.dumps(bounded))
        self.assertLess(len(bounded["coverage_matches"]["arithmetic"]["test_id"]), 1000)
        self.assertTrue(bounded["evaluation_detail_truncated"])


if __name__ == "__main__":
    unittest.main()
