"""Adversarial guard tests for tools/three_tier_evaluation.py.

These tests exist because mutation analysis showed that the tool's safety guards
(dispatch flag, spend and call ceilings, authorization lifecycle, scope, blinding
and gate disposition) could be disabled without a test failing.  Every test here
runs offline against a synthetic provider and temporary SQLite databases.  The
assertions observe authoritative state (the campaign database, reservations,
authorization events and provider call counts), not return values alone.  No test
sets a real API key or contacts a provider.
"""

import contextlib
import copy
import dataclasses
import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from orchestration.providers.base import ExecutionResult, ExecutionTelemetry
from tests.qa_intake_support import inputs_for, ref, valid_intake, verifier_result
from tests.three_tier_support import estimator_patch
from tests.test_three_tier_evaluation import (
    CampaignOfflineProvider,
    campaign_env,
    recovery_authorization,
    recovery_execution_authorization,
)
from tools import three_tier_evaluation as tool
from tools.three_tier_evaluation import (
    AUTHORIZATION_ENV,
    FORBIDDEN_VERIFIER_KEYS,
    RECOVERY_AUTHORIZATION_ENV,
    RECOVERY_EXECUTION_AUTHORIZATION_ENV,
    RECOVERY_EXECUTION_ENV,
    SPEND_AUTHORIZATION_ENV,
    CampaignBudgetedDispatchExecutor,
    CampaignBudgetExceeded,
    CampaignCoordinator,
    CampaignGateDisposition,
    ExecutionScope,
    RecoveryAuthorization,
    RecoveryExecutionAuthorization,
    apply_gate_disposition_migration,
    apply_recovery_authorization_migration,
    apply_recovery_migration,
    blinded_verifier_context,
    campaign_execution_scope,
    campaign_preflight,
    conservative_campaign_ceiling,
    evaluate_qa_intake,
    load_cases,
    recovery_binding_preview,
    recovery_execution_preflight,
    recovery_execution_scope,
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

_REAL_ESTIMATOR_CHECK = tool.input_estimator_available  # captured before the module fixture patches it
MODELS = {"economy": "gpt-5.6-luna", "standard": "gpt-5.6-terra", "high_reasoning": "gpt-5.6-sol"}


class _Delegate:
    """Provider-side stand-in whose dispatch is a test failure."""

    authorization = None

    def __init__(self):
        self.executed = 0

    def attempt_descriptor(self, role_id, tier):
        return {"provider": "offline", "model": MODELS[tier]}

    def prepare_request(self, **kwargs):
        return {}

    def execute(self, **kwargs):
        self.executed += 1
        return {"telemetry": {"estimated_cost": .01}}


def seed_reservations(db, groups):
    """Insert synthetic reservation rows directly: (tier, count, status, cost)."""
    CampaignCoordinator(db).close()
    connection = sqlite3.connect(db)
    index = 0
    for tier, count, status, cost in groups:
        for _ in range(count):
            index += 1
            connection.execute(
                "INSERT INTO call_reservations VALUES(?,?,?,?,?,?,?)",
                (f"seed-{index}", "seeded-run", "seed-role", tier, 1, status, cost),
            )
    connection.commit()
    connection.close()


def finalized(**counts):
    return [(tier, count, "FINALIZED", .001) for tier, count in counts.items()]


def flagged_env(**overrides):
    return campaign_env(**{AUTHORIZATION_ENV: "1", **overrides})


class Spy:
    """Capture the dispatch guard that a runner hands to the dispatch executor."""

    def __init__(self):
        self.guard = None
        self._original = CampaignBudgetedDispatchExecutor.__init__

    def __enter__(self):
        spy = self
        original = self._original

        def init(executor, *args, **kwargs):
            spy.guard = kwargs.get("execution_guard")
            original(executor, *args, **kwargs)

        self._patch = patch.object(CampaignBudgetedDispatchExecutor, "__init__", init)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()


class RunnerDispatchFlagTests(unittest.TestCase):
    """The runner must not dispatch without the explicit flag, whatever else is set."""

    def refused(self, env, *, db_exists=False):
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "campaign.db"
            with self.assertRaises(CampaignBudgetExceeded) as caught:
                run_authorized_campaign(campaign_db_path=db, environ=env, provider_factory=lambda config: calls.append(config))
            self.assertEqual([], calls, "provider factory must not be reached")
            self.assertEqual(db_exists, db.exists(), "no campaign database may be created on refusal")
        return str(caught.exception)

    def test_runner_refuses_when_flag_absent_even_with_api_key_and_full_config(self):
        env = campaign_env()
        self.assertTrue(env["OPENAI_API_KEY"])
        self.assertNotIn(AUTHORIZATION_ENV, env)
        message = self.refused(env)
        self.assertIn(AUTHORIZATION_ENV, message)

    def test_runner_refuses_false_like_flag_values(self):
        for value in ("", "0", "false", "true", "yes", "enabled", " 1", "1 ", "01"):
            with self.subTest(value=value):
                self.assertIn(AUTHORIZATION_ENV, self.refused(campaign_env(**{AUTHORIZATION_ENV: value})))

    def test_runner_refuses_every_recovery_input_even_when_fully_authorized_otherwise(self):
        reconciliation = recovery_authorization()
        inputs = {
            RECOVERY_AUTHORIZATION_ENV: json.dumps(reconciliation.__dict__),
            RECOVERY_EXECUTION_AUTHORIZATION_ENV: json.dumps(recovery_execution_authorization(reconciliation=reconciliation).__dict__),
            RECOVERY_EXECUTION_ENV: "1",
        }
        for name, value in inputs.items():
            with self.subTest(name):
                self.assertIn("refuses recovery authorization", self.refused(flagged_env(**{name: value})))

    def test_runner_refuses_when_the_token_estimator_is_unavailable(self):
        with estimator_patch(False):
            check = campaign_preflight(flagged_env(), campaign_db_path=Path("unused.db"), run_requested=True, preflight_only=False)
            self.assertFalse(check["execution_authorized"])
            self.assertIn("tiktoken estimator is unavailable", check["safety_errors"])
            self.assertIn("tiktoken estimator is unavailable", self.refused(flagged_env()))

    def test_runner_refuses_flag_without_api_key(self):
        env = flagged_env()
        del env["OPENAI_API_KEY"]
        self.assertIn("credentials", self.refused(env))

    def test_runner_refuses_flag_with_insufficient_or_missing_spend(self):
        self.assertIn("exceeds authorized", self.refused(flagged_env(**{SPEND_AUTHORIZATION_ENV: "5.00"})))
        env = flagged_env()
        del env[SPEND_AUTHORIZATION_ENV]
        self.assertIn(SPEND_AUTHORIZATION_ENV, self.refused(env))

    def test_runner_refuses_service_tier_that_is_not_default_even_if_preflight_passes(self):
        real = tool.OpenAIProviderConfig.from_environment

        def wrong_tier(provider, environ):
            return dataclasses.replace(real(provider, environ), service_tier="auto")

        with patch.object(tool.OpenAIProviderConfig, "from_environment", side_effect=wrong_tier):
            self.assertIn("service_tier=default", self.refused(flagged_env()))

    def test_cli_run_with_only_api_key_never_constructs_a_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "campaign.db"
            with patch.dict("os.environ", campaign_env(), clear=True), patch.object(
                sys, "argv", ["three_tier_evaluation.py", "--run", "--campaign-db", str(db)]
            ), patch.object(tool, "OpenAIProvider") as provider, contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    campaign_main()
            provider.assert_not_called()
            self.assertFalse(db.exists())
            self.assertIn(AUTHORIZATION_ENV, str(caught.exception))

    def test_cli_run_without_campaign_db_is_refused_before_any_runner(self):
        with patch.dict("os.environ", flagged_env(), clear=True), patch.object(sys, "argv", ["three_tier_evaluation.py", "--run"]), patch.object(
            tool, "run_authorized_campaign"
        ) as runner, patch.object(tool, "OpenAIProvider") as provider, contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                campaign_main()
        runner.assert_not_called()
        provider.assert_not_called()
        self.assertIn("campaign-db", str(caught.exception))

    def test_run_requested_with_preflight_only_is_never_authorized(self):
        with tempfile.TemporaryDirectory() as directory:
            check = campaign_preflight(flagged_env(), campaign_db_path=Path(directory) / "c.db", run_requested=True, preflight_only=True)
        self.assertTrue(check["authorization_flag_configured"])
        self.assertFalse(check["execution_authorized"])
        with self.assertRaises(CampaignBudgetExceeded):
            require_campaign_execution(check)
        with self.assertRaises(CampaignBudgetExceeded):
            require_campaign_execution({"preflight_only": True, "execution_authorized": True})

    def test_missing_db_or_credentials_each_block_authorization(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "c.db"
            self.assertTrue(campaign_preflight(flagged_env(), campaign_db_path=db, run_requested=True, preflight_only=False)["execution_authorized"])
            no_db = campaign_preflight(flagged_env(), campaign_db_path=None, run_requested=True, preflight_only=False)
            self.assertIn("campaign-db", " ".join(no_db["execution_errors"]))
            env = flagged_env()
            del env["OPENAI_API_KEY"]
            no_key = campaign_preflight(env, campaign_db_path=db, run_requested=True, preflight_only=False)
            self.assertFalse(no_key["execution_authorized"])
            self.assertIn("credentials", " ".join(no_key["execution_errors"]))

    def test_dispatch_guard_rechecks_flag_key_and_spend_after_a_complete_run(self):
        env = flagged_env()
        with tempfile.TemporaryDirectory() as directory, Spy() as spy:
            db = Path(directory) / "campaign.db"
            run_authorized_campaign(campaign_db_path=db, environ=env, provider_factory=lambda config: CampaignOfflineProvider(config))
            self.assertIsNotNone(spy.guard)
            spy.guard()
            flag = env.pop(AUTHORIZATION_ENV)
            with self.assertRaisesRegex(CampaignBudgetExceeded, AUTHORIZATION_ENV):
                spy.guard()
            env[AUTHORIZATION_ENV] = flag
            key = env.pop("OPENAI_API_KEY")
            with self.assertRaisesRegex(CampaignBudgetExceeded, "credentials"):
                spy.guard()
            env["OPENAI_API_KEY"] = key
            env[SPEND_AUTHORIZATION_ENV] = "1.00"
            with self.assertRaisesRegex(CampaignBudgetExceeded, "exceeds"):
                spy.guard()

    def test_flag_removed_mid_run_stops_the_next_dispatch_and_rolls_back_its_reservation(self):
        env = flagged_env()

        class RevokingProvider(CampaignOfflineProvider):
            def execute(self, request):
                result = super().execute(request)
                env.pop(AUTHORIZATION_ENV, None)
                return result

        holder = {}

        def factory(config):
            holder["provider"] = RevokingProvider(config)
            return holder["provider"]

        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "campaign.db"
            with self.assertRaisesRegex(CampaignBudgetExceeded, AUTHORIZATION_ENV):
                run_authorized_campaign(campaign_db_path=db, environ=env, provider_factory=factory)
            self.assertEqual(1, len(holder["provider"].requests))
            connection = sqlite3.connect(db)
            try:
                statuses = [row[0] for row in connection.execute("SELECT status FROM call_reservations ORDER BY rowid")]
            finally:
                connection.close()
        self.assertEqual(1, sum(status in ("DISPATCHED", "FINALIZED") for status in statuses))
        self.assertNotIn("RESERVED", statuses)


class CaseAuthorizationTests(unittest.TestCase):
    def test_tampered_case_allowlist_is_refused_before_any_dispatch(self):
        document = json.loads(tool.FIXTURE_FILE.read_text(encoding="utf-8"))
        calls = []
        for name, change in (
            ("expansion promoted", lambda d: d.update(pilot_case_ids=d["pilot_case_ids"] + d["expansion_case_ids"][:1])),
            ("pilot shrunk", lambda d: d.update(pilot_case_ids=d["pilot_case_ids"][:2])),
            ("expansion emptied", lambda d: d.update(expansion_case_ids=[])),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                candidate = json.loads(json.dumps(document))
                change(candidate)
                fixture = Path(directory) / "cases.json"
                fixture.write_text(json.dumps(candidate), encoding="utf-8")
                with patch.object(tool, "FIXTURE_FILE", fixture):
                    with self.assertRaisesRegex(ValueError, "does not match the approved"):
                        load_cases()
                    with self.assertRaises(ValueError):
                        run_authorized_campaign(campaign_db_path=Path(directory) / "c.db", environ=flagged_env(), provider_factory=lambda config: calls.append(config))
                self.assertFalse((Path(directory) / "c.db").exists() and CampaignCoordinator(Path(directory) / "c.db").counts()["total"] > 0)
        self.assertEqual([], calls)

    def test_preflight_reports_expansion_unauthorized_and_pilot_exact(self):
        check = campaign_preflight(campaign_env())
        self.assertIs(False, check["expansion_authorized"])
        self.assertEqual(["explicit-calculator", "conflicting-rounding", "planned-vs-implemented"], check["pilot_case_ids"])
        self.assertEqual(["ambiguous-calculator", "pagination-boundary"], check["expansion_case_ids"])

    def test_run_registration_rejects_unknown_classifications_and_second_natural_run(self):
        with tempfile.TemporaryDirectory() as directory:
            coordinator = CampaignCoordinator(Path(directory) / "c.db")
            try:
                for kind, arm in (("paired", "NATURAL"), ("natural", "A"), ("weird", "A"), ("paired", "C")):
                    with self.subTest(kind=kind, arm=arm), self.assertRaisesRegex(CampaignBudgetExceeded, "invalid campaign run classification"):
                        coordinator.register_run(run_key=f"{kind}-{arm}", case_id="explicit-calculator", arm=arm, run_kind=kind)
                coordinator.register_run(run_key="natural", case_id="explicit-calculator", arm="NATURAL", run_kind="natural")
                with self.assertRaisesRegex(CampaignBudgetExceeded, "only one natural run"):
                    coordinator.register_run(run_key="natural-2", case_id="conflicting-rounding", arm="NATURAL", run_kind="natural")
                self.assertEqual(1, coordinator.connection.execute("SELECT COUNT(*) FROM campaign_runs").fetchone()[0])
            finally:
                coordinator.close()

    def test_run_key_reused_with_a_different_identity_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            coordinator = CampaignCoordinator(Path(directory) / "c.db")
            try:
                coordinator.register_run(run_key="k", case_id="explicit-calculator", arm="A", run_kind="paired")
                with self.assertRaisesRegex(CampaignBudgetExceeded, "conflicts with existing accounting identity"):
                    coordinator.resume_or_register(run_key="k", case_id="explicit-calculator", arm="B", run_kind="paired")
            finally:
                coordinator.close()


class SpendAndCeilingGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "campaign.db"

    def preflight(self, env=None):
        return campaign_preflight(env or flagged_env(), campaign_db_path=self.db, run_requested=True, preflight_only=False)

    def test_invalid_spend_authorization_values_never_authorize(self):
        for value in ("nan", "inf", "-inf", "-1", "abc", ""):
            with self.subTest(value=value):
                check = self.preflight(flagged_env(**{SPEND_AUTHORIZATION_ENV: value}))
                self.assertFalse(check["execution_authorized"])
                self.assertIn("finite non-negative", " ".join(check["execution_errors"]))

    def test_observed_cost_above_authorized_spend_blocks_authorization(self):
        seed_reservations(self.db, [("economy", 1, "FINALIZED", 7.0)])
        check = self.preflight()
        self.assertFalse(check["execution_authorized"])
        self.assertIn("observed campaign cost exceeds", " ".join(check["execution_errors"]))
        self.assertEqual(7.0, check["actual_observed_cost"])

    def test_unknown_observed_cost_is_incomplete_never_zero(self):
        seed_reservations(self.db, [("economy", 1, "RESERVED", None)])
        check = self.preflight()
        self.assertFalse(check["observed_cost_complete"])
        self.assertIsNone(check["actual_observed_cost"])
        self.assertIsNone(check["remaining_authorized_spend"])

    def test_persistent_ceilings_are_enforced_at_and_over_each_limit(self):
        at_limit = {"economy": 4, "standard": 10, "high_reasoning": 15}
        seed_reservations(self.db, finalized(**at_limit))
        ok = self.preflight()
        self.assertEqual(29, ok["reservation_count"])
        self.assertEqual([], [e for e in ok["execution_errors"] if "ceiling" in e])
        self.assertTrue(ok["execution_authorized"])
        cases = (
            ({"economy": 4, "standard": 10, "high_reasoning": 16}, "total call ceiling"),
            ({"economy": 5}, "economy model ceiling"),
            ({"standard": 11}, "standard model ceiling"),
            ({"high_reasoning": 17}, "high_reasoning model ceiling"),
            ({"bogus": 1}, "bogus model ceiling"),
        )
        for counts, message in cases:
            with self.subTest(counts=counts):
                db = Path(self.temp.name) / f"over-{message.replace(' ', '-')}.db"
                seed_reservations(db, finalized(**counts))
                check = campaign_preflight(flagged_env(), campaign_db_path=db, run_requested=True, preflight_only=False)
                self.assertFalse(check["execution_authorized"])
                self.assertIn(message, " ".join(check["execution_errors"]))

    def test_unresolved_dispatched_attempt_blocks_authorization(self):
        seed_reservations(self.db, [("high_reasoning", 1, "DISPATCHED", None)])
        check = self.preflight()
        self.assertFalse(check["execution_authorized"])
        self.assertIn("unresolved dispatched attempt", " ".join(check["execution_errors"]))

    def reserve_after_seeding(self, groups, *, run_key, case_id, arm, kind, role, tier, attempt=1):
        self.counter = getattr(self, "counter", 0) + 1
        db = Path(self.temp.name) / f"reserve-{self.counter}.db"
        seed_reservations(db, groups)
        coordinator = CampaignCoordinator(db)
        try:
            coordinator.register_run(run_key=run_key, case_id=case_id, arm=arm, run_kind=kind)
            return coordinator.reserve(run_key=run_key, role_id=role, tier=tier, attempt=attempt)
        finally:
            coordinator.close()

    def test_reserve_enforces_each_model_cap_exactly(self):
        cases = (
            ("economy", 4, dict(run_key="b", case_id="explicit-calculator", arm="B", kind="paired", role="intake_analyst")),
            ("standard", 10, dict(run_key="natural", case_id="explicit-calculator", arm="NATURAL", kind="natural", role="requirements_analyst")),
            ("high_reasoning", 16, dict(run_key="a", case_id="explicit-calculator", arm="A", kind="paired", role="adversarial_verifier")),
        )
        for tier, cap, kwargs in cases:
            with self.subTest(tier=tier):
                self.reserve_after_seeding(finalized(**{tier: cap - 1}), tier=tier, **kwargs)
                with self.assertRaisesRegex(CampaignBudgetExceeded, "model call ceiling"):
                    self.reserve_after_seeding(finalized(**{tier: cap}), tier=tier, **kwargs)

    def test_reserve_enforces_total_ceiling_exactly(self):
        kwargs = dict(run_key="a", case_id="explicit-calculator", arm="A", kind="paired", role="adversarial_verifier", tier="high_reasoning")
        self.reserve_after_seeding(finalized(economy=4, standard=10, high_reasoning=14), **kwargs)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "campaign-wide provider call ceiling"):
            self.reserve_after_seeding(finalized(economy=4, standard=10, high_reasoning=15), **kwargs)

    def test_rolled_back_reservations_do_not_consume_capacity(self):
        groups = finalized(economy=4, standard=10, high_reasoning=14) + [("high_reasoning", 5, "ROLLED_BACK", None)]
        key = self.reserve_after_seeding(groups, run_key="a", case_id="explicit-calculator", arm="A", kind="paired", role="adversarial_verifier", tier="high_reasoning")
        self.assertEqual("a:adversarial_verifier:1", key)

    def test_role_tier_pairs_and_intake_path_are_enforced(self):
        with tempfile.TemporaryDirectory() as directory:
            coordinator = CampaignCoordinator(Path(directory) / "c.db")
            try:
                coordinator.register_run(run_key="a", case_id="explicit-calculator", arm="A", run_kind="paired")
                coordinator.register_run(run_key="b", case_id="explicit-calculator", arm="B", run_kind="paired")
                for run_key, role, tier in (
                    ("a", "adversarial_verifier", "economy"),
                    ("a", "adversarial_verifier", "standard"),
                    ("a", "intake_analyst", "economy"),
                    ("b", "intake_analyst", "high_reasoning"),
                    ("b", "requirements_analyst", "standard"),
                    ("b", "adversarial_verifier", "bogus"),
                ):
                    with self.subTest(run=run_key, role=role, tier=tier), self.assertRaises(CampaignBudgetExceeded):
                        coordinator.reserve(run_key=run_key, role_id=role, tier=tier, attempt=1)
                with self.assertRaisesRegex(CampaignBudgetExceeded, "Intake campaign path"):
                    coordinator.reserve(run_key="b", role_id="intake_analyst", tier="standard", attempt=1)
                coordinator.reserve(run_key="b", role_id="intake_analyst", tier="economy", attempt=1)
                with self.assertRaisesRegex(CampaignBudgetExceeded, "Intake campaign path"):
                    coordinator.reserve(run_key="b", role_id="intake_analyst", tier="economy", attempt=2)
                self.assertEqual(1, coordinator.counts()["total"])
            finally:
                coordinator.close()

    def test_per_run_and_per_role_caps_hold_exactly_for_every_run_kind(self):
        with tempfile.TemporaryDirectory() as directory:
            coordinator = CampaignCoordinator(Path(directory) / "c.db")
            try:
                coordinator.register_run(run_key="b", case_id="explicit-calculator", arm="B", run_kind="paired")
                for attempt, tier in ((1, "economy"), (2, "standard"), (3, "standard")):
                    coordinator.reserve(run_key="b", role_id="intake_analyst", tier=tier, attempt=attempt)
                for attempt in (1, 2):
                    coordinator.reserve(run_key="b", role_id="adversarial_verifier", tier="high_reasoning", attempt=attempt)
                for role, tier in (("adversarial_verifier", "high_reasoning"), ("intake_analyst", "standard")):
                    with self.assertRaisesRegex(CampaignBudgetExceeded, "per-run or per-role"):
                        coordinator.reserve(run_key="b", role_id=role, tier=tier, attempt=4)
                self.assertEqual(5, coordinator.counts()["total"])
                coordinator.register_run(run_key="natural", case_id="explicit-calculator", arm="NATURAL", run_kind="natural")
                for attempt, tier in ((1, "standard"), (2, "standard"), (3, "high_reasoning")):
                    coordinator.reserve(run_key="natural", role_id="requirements_analyst", tier=tier, attempt=attempt)
                with self.assertRaisesRegex(CampaignBudgetExceeded, "per-run or per-role"):
                    coordinator.reserve(run_key="natural", role_id="requirements_analyst", tier="high_reasoning", attempt=4)
            finally:
                coordinator.close()

    def test_negative_or_non_finite_prices_are_rejected(self):
        pricing = json.loads(campaign_env()["AQP_OPENAI_PRICING_JSON"])
        for key in ("input_per_million", "cached_input_per_million", "cache_write_per_million", "output_per_million"):
            for bad in (-1, float("inf"), float("nan"), True, "1"):
                with self.subTest(key=key, bad=bad):
                    broken = json.loads(json.dumps(pricing))
                    broken["gpt-5.6-sol"][key] = bad
                    with self.assertRaises(ValueError):
                        conservative_campaign_ceiling(broken)

    def test_ceiling_matches_independent_arithmetic_and_uses_most_expensive_legal_mix(self):
        pricing = json.loads(campaign_env()["AQP_OPENAI_PRICING_JSON"])
        mix, ceiling, per_call = conservative_campaign_ceiling(pricing)
        luna = (32000 * .25 + 4096 * 1.2) / 1e6
        terra = (32000 * 2.5 + 4096 * 12) / 1e6
        sol = (32000 * 5 + 4096 * 20) / 1e6
        self.assertAlmostEqual(luna, per_call["gpt-5.6-luna"], places=12)
        self.assertAlmostEqual(terra, per_call["gpt-5.6-terra"], places=12)
        self.assertAlmostEqual(sol, per_call["gpt-5.6-sol"], places=12)
        self.assertEqual((4, 9, 16), (mix.luna, mix.terra, mix.sol))
        self.assertAlmostEqual(4 * luna + 9 * terra + 16 * sol, ceiling, places=9)
        self.assertAlmostEqual(5.0847488, ceiling, places=9)
        # Make Terra the dearest so that the alternative Requirements path wins.
        dear = json.loads(json.dumps(pricing))
        dear["gpt-5.6-terra"] = {"input_per_million": 50, "cached_input_per_million": 1, "cache_write_per_million": 1, "output_per_million": 50}
        mix2, ceiling2, costs2 = conservative_campaign_ceiling(dear)
        self.assertEqual((4, 10, 15), (mix2.luna, mix2.terra, mix2.sol))
        self.assertAlmostEqual(4 * luna + 10 * costs2["gpt-5.6-terra"] + 15 * sol, ceiling2, places=9)

    def test_recovery_exposure_is_checked_against_spend_and_reproduced_from_pricing(self):
        reconciliation = recovery_authorization()
        env = campaign_env(**{RECOVERY_AUTHORIZATION_ENV: json.dumps(reconciliation.__dict__), SPEND_AUTHORIZATION_ENV: "5.2"})
        check = campaign_preflight(env)
        self.assertIn("recovery conservative exposure exceeds authorized campaign spend", check["execution_errors"])
        self.assertNotIn("derived conservative campaign ceiling exceeds authorized campaign spend", check["execution_errors"])
        pricing = json.loads(env["AQP_OPENAI_PRICING_JSON"])
        pricing["gpt-5.6-sol"]["output_per_million"] = 21
        env2 = campaign_env(**{RECOVERY_AUTHORIZATION_ENV: json.dumps(reconciliation.__dict__), "AQP_OPENAI_PRICING_JSON": json.dumps(pricing), SPEND_AUTHORIZATION_ENV: "9.0"})
        self.assertIn("configured pricing does not reproduce the authorized recovery exposure", campaign_preflight(env2)["execution_errors"])
        good = campaign_preflight(campaign_env(**{RECOVERY_AUTHORIZATION_ENV: json.dumps(reconciliation.__dict__)}))
        self.assertEqual([], good["execution_errors"])


class CostAccountingAndPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.coordinator = CampaignCoordinator(Path(self.temp.name) / "c.db")
        self.addCleanup(self.coordinator.close)
        self.coordinator.register_run(run_key="a", case_id="explicit-calculator", arm="A", run_kind="paired")

    def status(self, key):
        return self.coordinator.connection.execute("SELECT status,estimated_cost FROM call_reservations WHERE reservation_key=?", (key,)).fetchone()

    def test_invalid_cost_telemetry_is_rejected_and_leaves_the_attempt_unresolved(self):
        key = self.coordinator.reserve(run_key="a", role_id="adversarial_verifier", tier="high_reasoning", attempt=1)
        self.coordinator.dispatched(key)
        for bad in (-.01, float("nan"), float("inf"), True, "0.1"):
            with self.subTest(bad=bad), self.assertRaisesRegex(CampaignBudgetExceeded, "invalid cost telemetry"):
                self.coordinator.finalize(key, bad)
        self.assertEqual(("DISPATCHED", None), tuple(self.status(key)))
        self.coordinator.finalize(key, None)
        self.assertEqual(("FINALIZED", None), tuple(self.status(key)))
        self.assertFalse(self.coordinator.cost_summary(6.0)["observed_cost_complete"])

    def test_only_reserved_attempts_can_dispatch_and_only_dispatched_can_finalize(self):
        key = self.coordinator.reserve(run_key="a", role_id="adversarial_verifier", tier="high_reasoning", attempt=1)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "lacks a dispatched"):
            self.coordinator.finalize(key, .01)
        self.assertEqual("RESERVED", self.status(key)[0])
        self.coordinator.dispatched(key)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "lacks an active reservation"):
            self.coordinator.dispatched(key)
        self.coordinator.finalize(key, .01)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "lacks an active reservation"):
            self.coordinator.dispatched(key)
        self.assertEqual(("FINALIZED", .01), tuple(self.status(key)))

    def test_completed_report_is_bounded_and_cannot_be_overwritten(self):
        with self.assertRaisesRegex(CampaignBudgetExceeded, "size limit"):
            self.coordinator.complete_run("a", {"padding": "x" * 70_000})
        self.assertEqual("PENDING", self.coordinator.connection.execute("SELECT status FROM campaign_runs WHERE run_key='a'").fetchone()[0])
        self.coordinator.complete_run("a", {"ok": 1})
        with self.assertRaisesRegex(CampaignBudgetExceeded, "pending accounting record"):
            self.coordinator.complete_run("a", {"ok": 2})
        stored = self.coordinator.connection.execute("SELECT report_json FROM campaign_runs WHERE run_key='a'").fetchone()[0]
        self.assertEqual({"ok": 1}, json.loads(stored))

    def test_finalized_run_without_report_is_not_silently_retried(self):
        key = self.coordinator.reserve(run_key="a", role_id="adversarial_verifier", tier="high_reasoning", attempt=1)
        self.coordinator.dispatched(key)
        self.coordinator.finalize(key, .01)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "finalized paid attempts"):
            self.coordinator.resume_or_register(run_key="a", case_id="explicit-calculator", arm="A", run_kind="paired")
        self.assertEqual(1, self.coordinator.counts()["total"])

    def test_dispatched_run_is_not_automatically_retried(self):
        key = self.coordinator.reserve(run_key="a", role_id="adversarial_verifier", tier="high_reasoning", attempt=1)
        self.coordinator.dispatched(key)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "automatic paid retry is forbidden"):
            self.coordinator.resume_or_register(run_key="a", case_id="explicit-calculator", arm="A", run_kind="paired")
        self.assertEqual("DISPATCHED", self.status(key)[0])

    def test_execute_requires_a_reservation_made_by_prepare(self):
        delegate = _Delegate()
        wrapper = CampaignBudgetedDispatchExecutor(delegate, self.coordinator, run_key="a", execution_scope=campaign_execution_scope("a", {"adversarial_verifier"}))
        kwargs = {"role_id": "adversarial_verifier", "task_id": "adversarial_verify", "tier": "high_reasoning", "attempt": 1}
        with self.assertRaisesRegex(CampaignBudgetExceeded, "lacks a campaign reservation"):
            wrapper.execute(**kwargs)
        self.assertEqual((0, 0), (delegate.executed, self.coordinator.counts()["total"]))


class ExecutionScopeTests(unittest.TestCase):
    IDENTITY = dict(run_key="r", role_id="adversarial_verifier", task_id="adversarial_verify", tier="high_reasoning", model="gpt-5.6-sol")

    def scope(self, mode="campaign"):
        attempts = frozenset(("r", "adversarial_verifier", "adversarial_verify", "high_reasoning", "gpt-5.6-sol", n) for n in (1, 2))
        return ExecutionScope(mode=mode, allowed_run_keys=frozenset({"r"}), allowed_provider_attempts=attempts)

    def test_attempt_outside_scope_is_refused(self):
        scope = self.scope()
        for change in ({"run_key": "other"}, {"tier": "standard"}, {"model": "gpt-5.6-terra"}, {"role_id": "intake_analyst"}, {"task_id": "qa_intake"}):
            with self.subTest(change=change), self.assertRaisesRegex(CampaignBudgetExceeded, "outside the current command"):
                scope.assert_allows(**{**self.IDENTITY, **change}, attempt=1)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "outside the current command"):
            scope.assert_allows(**self.IDENTITY, attempt=3)

    def test_an_attempt_identity_can_be_dispatched_only_once_per_command(self):
        scope = self.scope()
        identity = scope.assert_allows(**self.IDENTITY, attempt=1)
        scope.record_dispatch(identity)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "already been dispatched"):
            scope.assert_allows(**self.IDENTITY, attempt=1)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "already been dispatched"):
            scope.record_dispatch(identity)

    def test_completed_scope_refuses_everything(self):
        scope = self.scope()
        scope.mark_complete()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "already complete"):
            scope.assert_allows(**self.IDENTITY, attempt=1)

    def test_repair_authorization_must_derive_from_a_dispatched_attempt_one_in_recovery_mode(self):
        recovery = self.scope("recovery_only")
        first = recovery.assert_allows(**self.IDENTITY, attempt=1)
        second = (*first[:-1], 2)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "repair authorization must derive"):
            recovery.authorize_repair(first)  # not yet dispatched
        recovery.record_dispatch(first)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "repair authorization must derive"):
            recovery.authorize_repair(second)  # attempt 2 cannot authorize itself
        with self.assertRaisesRegex(CampaignBudgetExceeded, "lacks result-bound repair"):
            recovery.assert_allows(**self.IDENTITY, attempt=2)
        campaign = self.scope("campaign")
        campaign.record_dispatch(campaign.assert_allows(**self.IDENTITY, attempt=1))
        with self.assertRaisesRegex(CampaignBudgetExceeded, "repair authorization must derive"):
            campaign.authorize_repair(first)
        recovery.authorize_repair(first)
        self.assertEqual(second, recovery.assert_allows(**self.IDENTITY, attempt=2))

    def test_campaign_scope_contains_exactly_the_legal_attempt_paths(self):
        scope = campaign_execution_scope("k", {"requirements_analyst", "intake_analyst", "adversarial_verifier"})
        expected = {
            ("k", "requirements_analyst", "requirements_analysis", "standard", "gpt-5.6-terra", 1),
            ("k", "requirements_analyst", "requirements_analysis", "standard", "gpt-5.6-terra", 2),
            ("k", "requirements_analyst", "requirements_analysis", "high_reasoning", "gpt-5.6-sol", 2),
            ("k", "requirements_analyst", "requirements_analysis", "high_reasoning", "gpt-5.6-sol", 3),
            ("k", "intake_analyst", "qa_intake", "economy", "gpt-5.6-luna", 1),
            ("k", "intake_analyst", "qa_intake", "standard", "gpt-5.6-terra", 2),
            ("k", "intake_analyst", "qa_intake", "standard", "gpt-5.6-terra", 3),
            ("k", "adversarial_verifier", "adversarial_verify", "high_reasoning", "gpt-5.6-sol", 1),
            ("k", "adversarial_verifier", "adversarial_verify", "high_reasoning", "gpt-5.6-sol", 2),
        }
        self.assertEqual(expected, set(scope.allowed_provider_attempts))
        self.assertEqual({"k"}, set(scope.allowed_run_keys))
        arm_a = campaign_execution_scope("k", {"adversarial_verifier"})
        self.assertEqual({a for a in expected if a[1] == "adversarial_verifier"}, set(arm_a.allowed_provider_attempts))


class VerifierBlindingTests(unittest.TestCase):
    def test_every_forbidden_key_is_refused_at_any_depth_and_in_any_case(self):
        self.assertEqual({"arm", "arm_id", "model", "tier", "routing", "routing_events", "cost", "latency", "latency_ms"}, set(FORBIDDEN_VERIFIER_KEYS))
        workflow = {"workflow_id": "qa-three-tier-demo", "node_id": "adversarial_verify", "input_evidence_manifest": []}
        for key in sorted(FORBIDDEN_VERIFIER_KEYS):
            for variant in (key, key.upper(), key.title()):
                shapes = {
                    "top": {"qa_intake": {variant: "x"}},
                    "list": {"qa_intake": {"items": [{variant: "x"}]}},
                    "tuple": {"qa_intake": {"items": ({variant: "x"},)}},
                    "deep": {"qa_intake": {"a": {"b": [{"c": {variant: 1}}]}}},
                }
                for shape, inputs in shapes.items():
                    with self.subTest(key=variant, shape=shape), self.assertRaisesRegex(ValueError, "forbidden evaluation metadata"):
                        blinded_verifier_context(inputs=inputs, workflow_context=workflow)

    def test_separator_and_case_variants_of_forbidden_keys_are_refused(self):
        workflow = {"workflow_id": "w", "node_id": "n", "input_evidence_manifest": []}
        for variant in ("arm-id", "ArmId", "ARM_ID", "arm id", "latency-ms", "LatencyMs", "routing.events", "routingEvents"):
            with self.subTest(variant), self.assertRaisesRegex(ValueError, "forbidden evaluation metadata"):
                blinded_verifier_context(inputs={"qa_intake": {"nested": [{variant: 1}]}}, workflow_context=workflow)
        # Unrelated keys that merely contain a forbidden word are not refused.
        blinded_verifier_context(inputs={"qa_intake": {"model_notes": 1, "armor": 1, "tiers": 1}}, workflow_context=workflow)

    def test_blinding_is_applied_by_the_dispatch_executor_before_any_reservation(self):
        with tempfile.TemporaryDirectory() as directory:
            coordinator = CampaignCoordinator(Path(directory) / "c.db")
            try:
                coordinator.register_run(run_key="a", case_id="explicit-calculator", arm="A", run_kind="paired")
                delegate = _Delegate()
                wrapper = CampaignBudgetedDispatchExecutor(delegate, coordinator, run_key="a", execution_scope=campaign_execution_scope("a", {"adversarial_verifier"}))
                with self.assertRaisesRegex(ValueError, "forbidden evaluation metadata"):
                    wrapper.prepare_request(
                        role_id="adversarial_verifier", task_id="adversarial_verify", tier="high_reasoning", attempt=1,
                        inputs={"qa_intake": {"arm": "A"}}, task_context={"workflow_context": {"workflow_id": "w", "node_id": "n"}},
                    )
                self.assertEqual((0, 0), (coordinator.counts()["total"], delegate.executed))
            finally:
                coordinator.close()

    def test_context_exposes_only_whitelisted_workflow_fields(self):
        context = blinded_verifier_context(
            inputs={"qa_intake": {"summary": "x"}},
            workflow_context={"workflow_id": "w", "node_id": "n", "input_evidence_manifest": [{"artifact_type": "t"}], "unrelated": "leak", "run_id": "r-1"},
        )
        self.assertEqual({"workflow_id", "node_id", "input_evidence_manifest"}, set(context["workflow_context"]))

    def test_recovery_refuses_a_verifier_input_that_differs_from_the_approved_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            coordinator = CampaignCoordinator(Path(directory) / "c.db")
            try:
                coordinator.register_run(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired")
                original = coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1)
                coordinator.dispatched(original)
                reconciliation = recovery_authorization()  # blinded_input_hash is an unrelated value
                coordinator.record_reconciliation(reconciliation)
                delegate = _Delegate()
                execution = recovery_execution_authorization(reconciliation=reconciliation)
                wrapper = CampaignBudgetedDispatchExecutor(delegate, coordinator, run_key="explicit-calculator:A", execution_scope=recovery_execution_scope(execution), recovery_authorization=reconciliation)
                with self.assertRaisesRegex(CampaignBudgetExceeded, "differs from the human-authorized recovery input"):
                    wrapper.prepare_request(
                        role_id="adversarial_verifier", task_id="adversarial_verify", tier="high_reasoning", attempt=1,
                        inputs={"qa_intake": {"summary": "x"}}, task_context={"workflow_context": {"workflow_id": "w", "node_id": "n"}},
                    )
                self.assertEqual(1, coordinator.counts()["total"])
                self.assertEqual(0, delegate.executed)
            finally:
                coordinator.close()


class RecoveryAuthorizationValueTests(unittest.TestCase):
    """Reconciliation and execution-authorization value validation, field by field."""

    def test_reconciliation_validation_rejects_each_bad_field(self):
        good = recovery_authorization()
        good.validate()
        cases = {
            "hash short": dict(blinded_input_hash="a" * 63),
            "hash uppercase": dict(rubric_hash="A" * 64),
            "hash non-string": dict(rubric_hash=None),
            "naive timestamp": dict(decision_timestamp="2026-09-01T23:30:00"),
            "bad timestamp": dict(decision_timestamp="yesterday"),
            "blank actor": dict(human_actor="  "),
            "blank reason": dict(reason=""),
            "blank evidence": dict(evidence_summary=""),
            "blank approval": dict(approval_reference=""),
            "blank id": dict(reconciliation_id=""),
            "oversize reason": dict(reason="x" * 501),
            "oversize evidence": dict(evidence_summary="x" * 1001),
            "oversize approval": dict(approval_reference="x" * 257),
            "oversize actor": dict(human_actor="x" * 129),
            "oversize id": dict(reconciliation_id="x" * 129),
            "other reservation": dict(original_reservation_key="explicit-calculator:B:intake_analyst:1"),
            "two replacements": dict(permitted_replacement_count=2),
            "other model": dict(model="gpt-5.6-terra"),
            "other arm": dict(arm="B"),
            "raised sol limit": dict(revised_sol_limit=18),
            "raised total": dict(revised_total_limit=31),
            "raised spend": dict(human_spend_ceiling=7.0),
            "raised exposure": dict(revised_conservative_exposure=6.0),
            "other treatment": dict(cost_treatment="ZERO"),
            "other decision": dict(decision_type="ACCEPTED"),
            "cheaper cost": dict(conservative_cost_amount=0.0),
        }
        for name, change in cases.items():
            with self.subTest(name), self.assertRaises(CampaignBudgetExceeded):
                dataclasses.replace(good, **change).validate()

    def test_execution_authorization_rejects_each_out_of_scope_field(self):
        now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
        reconciliation = recovery_authorization(**recovery_binding_preview())
        good = recovery_execution_authorization(reconciliation=reconciliation, now=now)
        good.validate(now=now)
        wrong = {
            "original_reservation_key": "x", "scenario": "conflicting-rounding", "arm": "B", "role": "intake_analyst",
            "tier": "standard", "model": "gpt-5.6-terra", "permitted_replacement_count": 2, "permitted_repair_count": 2,
            "input_token_limit": 64000, "output_token_limit": 8192, "service_tier": "auto", "total_exposure_limit": 31,
            "sol_exposure_limit": 18, "terra_exposure_limit": 11, "luna_exposure_limit": 5,
            "conservative_exposure_ceiling": 6.0, "human_spend_ceiling": 7.0,
        }
        for name, value in wrong.items():
            with self.subTest(name), self.assertRaisesRegex(CampaignBudgetExceeded, f"unauthorized {name}"):
                dataclasses.replace(good, **{name: value}).validate(now=now)
        for name in ("permitted_replacement_count", "permitted_repair_count"):
            with self.subTest(f"bool {name}"), self.assertRaisesRegex(CampaignBudgetExceeded, f"unauthorized {name}"):
                dataclasses.replace(good, **{name: True}).validate(now=now)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "unauthorized human_spend_ceiling"):
            dataclasses.replace(good, human_spend_ceiling=True).validate(now=now)
        for name in ("blinded_input_hash", "rubric_hash"):
            for bad in ("A" * 64, "a" * 63, None):
                with self.subTest(name, bad=bad), self.assertRaisesRegex(CampaignBudgetExceeded, "SHA-256"):
                    dataclasses.replace(good, **{name: bad}).validate(now=now)
        for name in ("authorization_id", "human_actor", "approval_reference", "reconciliation_id"):
            for bad in ("", "  "):
                with self.subTest(name, bad=bad), self.assertRaisesRegex(CampaignBudgetExceeded, "requires identity"):
                    dataclasses.replace(good, **{name: bad}).validate(now=now)

    def test_execution_authorization_time_rules(self):
        now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
        good = recovery_execution_authorization(now=now)
        future = (now + timedelta(seconds=10)).isoformat()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "after issued_at"):
            dataclasses.replace(good, issued_at=future, expires_at=future).validate(now=now)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "timezone-aware UTC"):
            good.validate(now=now.replace(tzinfo=None))
        with self.assertRaisesRegex(CampaignBudgetExceeded, "timezone-aware UTC"):
            good.validate(now=now.astimezone(timezone(timedelta(hours=2))))
        with self.assertRaisesRegex(CampaignBudgetExceeded, "expired"):
            good.validate(now=now + timedelta(minutes=60))
        good.validate(now=now + timedelta(minutes=59, seconds=59))
        with self.assertRaisesRegex(CampaignBudgetExceeded, "lifetime exceeds"):
            dataclasses.replace(good, expires_at=(now + timedelta(minutes=61)).isoformat()).validate(now=now)

    def test_execution_authorization_binding_to_reconciliation_is_checked_per_field(self):
        now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
        reconciliation = recovery_authorization(**recovery_binding_preview())
        good = recovery_execution_authorization(reconciliation=reconciliation, now=now)
        good.validate_binding(reconciliation)
        changes = {
            "reconciliation_id": "other", "original_reservation_key": "other", "scenario": "other", "arm": "B", "role": "other",
            "tier": "other", "model": "other", "blinded_input_hash": "1" * 64, "rubric_hash": "2" * 64,
            "permitted_replacement_count": 2, "human_spend_ceiling": 7.0,
        }
        for name, value in changes.items():
            with self.subTest(name), self.assertRaisesRegex(CampaignBudgetExceeded, "persisted reconciliation binding"):
                dataclasses.replace(good, **{name: value}).validate_binding(reconciliation)


class AuthorizationLifecycleGuardTests(unittest.TestCase):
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

    def events(self):
        return [row[0] for row in self.coordinator.connection.execute("SELECT event_type FROM recovery_authorization_events ORDER BY event_id")]

    def reservation_status(self, key):
        return self.coordinator.connection.execute("SELECT status FROM call_reservations WHERE reservation_key=?", (key,)).fetchone()[0]

    def register_and_reserve(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        replacement = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.reconciliation)
        self.coordinator.link_replacement(self.reconciliation, replacement)
        return replacement

    def revoke(self, **overrides):
        values = dict(actor="test-human", reference_or_reason="stop", occurred_at=self.now.isoformat(), now=self.now)
        values.update(overrides)
        self.coordinator.revoke_execution_authorization(self.authorization.authorization_id, **values)

    def env(self, authorization=None, **overrides):
        authorization = authorization or self.authorization
        env = campaign_env(**{
            RECOVERY_AUTHORIZATION_ENV: json.dumps(self.reconciliation.__dict__),
            RECOVERY_EXECUTION_AUTHORIZATION_ENV: json.dumps(authorization.__dict__),
        })
        env.update(overrides)
        return env

    # -- state derivation and payload binding ---------------------------------
    def test_state_is_expired_after_expiry_for_a_registered_authorization(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        self.assertEqual("ACTIVE", self.coordinator.execution_authorization_status(self.authorization, now=self.now))
        self.assertEqual("ACTIVE", self.coordinator.execution_authorization_status(self.authorization, now=self.now + timedelta(minutes=59, seconds=59)))
        self.assertEqual("EXPIRED", self.coordinator.execution_authorization_status(self.authorization, now=self.now + timedelta(minutes=60)))

    def test_same_id_with_a_different_payload_is_refused_everywhere(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        altered = dataclasses.replace(self.authorization, human_actor="someone-else")
        with self.assertRaisesRegex(CampaignBudgetExceeded, "different payload"):
            self.coordinator.register_execution_authorization(altered, self.reconciliation, now=self.now)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "different payload"):
            self.coordinator.execution_authorization_status(altered, now=self.now)
        preflight = recovery_execution_preflight(self.env(altered), self.db, now=self.now)
        self.assertFalse(preflight["recovery_execution_authorized"])
        self.assertIn("different payload", " ".join(preflight["recovery_execution_errors"]))
        self.assertEqual(1, self.coordinator.connection.execute("SELECT COUNT(*) FROM recovery_execution_authorizations").fetchone()[0])

    def test_registration_requires_binding_and_the_persisted_human_decision(self):
        other_rubric = dataclasses.replace(self.authorization, rubric_hash="1" * 64)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "persisted reconciliation binding"):
            self.coordinator.register_execution_authorization(other_rubric, self.reconciliation, now=self.now)
        other_approval = dataclasses.replace(self.reconciliation, approval_reference="a-different-approval")
        with self.assertRaisesRegex(CampaignBudgetExceeded, "persisted human decision"):
            self.coordinator.register_execution_authorization(self.authorization, other_approval, now=self.now)
        self.assertEqual(0, self.coordinator.connection.execute("SELECT COUNT(*) FROM recovery_execution_authorizations").fetchone()[0])

    # -- consumption ----------------------------------------------------------
    def test_revoked_or_expired_authorization_cannot_dispatch_and_leaves_reservation_untouched(self):
        replacement = self.register_and_reserve()
        self.revoke()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "not active"):
            self.coordinator.consume_and_dispatch(replacement, self.authorization, now=self.now)
        self.assertEqual(("RESERVED", ["REVOKED"]), (self.reservation_status(replacement), self.events()))

    def test_authorization_cannot_be_consumed_twice_or_for_a_non_reserved_attempt(self):
        replacement = self.register_and_reserve()
        self.coordinator.dispatched(replacement)  # already dispatched elsewhere
        with self.assertRaisesRegex(CampaignBudgetExceeded, "lacks an active reservation"):
            self.coordinator.consume_and_dispatch(replacement, self.authorization, now=self.now)
        self.assertEqual([], self.events())
        self.assertEqual("ACTIVE", self.coordinator.execution_authorization_status(self.authorization, now=self.now))

    def test_consumption_is_recorded_and_blocks_a_second_consumption(self):
        replacement = self.register_and_reserve()
        self.coordinator.consume_and_dispatch(replacement, self.authorization, now=self.now)
        self.assertEqual((["CONSUMED"], "DISPATCHED"), (self.events(), self.reservation_status(replacement)))
        with self.assertRaisesRegex(CampaignBudgetExceeded, "not active"):
            self.coordinator.consume_and_dispatch(replacement, self.authorization, now=self.now)
        self.assertEqual(["CONSUMED"], self.events())

    # -- revocation -----------------------------------------------------------
    def test_revocation_preconditions(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        issued = datetime.fromisoformat(self.authorization.issued_at)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "unknown"):
            self.coordinator.revoke_execution_authorization("nope", actor="test-human", reference_or_reason="x", occurred_at=self.now.isoformat(), now=self.now)
        for kwargs in ({"actor": " "}, {"reference_or_reason": ""}):
            with self.assertRaisesRegex(CampaignBudgetExceeded, "requires authorization ID"):
                self.revoke(**kwargs)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "materially in the future"):
            self.revoke(occurred_at=(self.now + timedelta(seconds=31)).isoformat())
        with self.assertRaisesRegex(CampaignBudgetExceeded, "precedes authorization issuance"):
            self.revoke(occurred_at=(issued - timedelta(seconds=1)).isoformat())
        self.assertEqual([], self.events())
        self.revoke()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "only an active authorization"):
            self.revoke()
        self.assertEqual(["REVOKED"], self.events())

    def test_consumed_authorization_cannot_be_revoked_without_an_unused_repair_grant(self):
        replacement = self.register_and_reserve()
        self.coordinator.consume_and_dispatch(replacement, self.authorization, now=self.now)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "only an active authorization"):
            self.revoke()
        self.assertEqual(["CONSUMED"], self.events())

    def test_used_repair_grant_cannot_be_revoked(self):
        replacement = self.register_and_reserve()
        self.coordinator.consume_and_dispatch(replacement, self.authorization, now=self.now)
        self.coordinator.finalize(replacement, .01)
        identity = f"{self.authorization.authorization_id}:attempt:2"
        self.coordinator.grant_repair(self.authorization, source_reservation_key=replacement, repair_identity=identity, reason="schema_validation_failed", now=self.now)
        repair = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=2, recovery_authorization=self.reconciliation)
        self.coordinator.consume_repair_and_dispatch(repair, self.authorization, repair_identity=identity, now=self.now)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "only an active authorization"):
            self.revoke()
        self.assertEqual(["CONSUMED", "REPAIR_GRANTED", "REPAIR_CONSUMED"], self.events())

    def test_repair_requires_a_consumed_replacement_and_a_matching_grant(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "consumed replacement"):
            self.coordinator.grant_repair(self.authorization, source_reservation_key="x", repair_identity="x", reason="r", now=self.now)
        self.assertEqual([], self.events())
        replacement = self.register_and_reserve()
        self.coordinator.consume_and_dispatch(replacement, self.authorization, now=self.now)
        self.coordinator.finalize(replacement, .01)
        identity = f"{self.authorization.authorization_id}:attempt:2"
        self.coordinator.grant_repair(self.authorization, source_reservation_key=replacement, repair_identity=identity, reason="schema_validation_failed", now=self.now)
        repair = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=2, recovery_authorization=self.reconciliation)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "unused result-bound"):
            self.coordinator.consume_repair_and_dispatch(repair, self.authorization, repair_identity="another-identity", now=self.now)
        self.assertEqual(("RESERVED", ["CONSUMED", "REPAIR_GRANTED"]), (self.reservation_status(repair), self.events()))

    def test_dispatch_wrapper_requires_active_authorization_before_reserving(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        self.revoke()
        before = self.coordinator.counts()["total"]
        delegate = _Delegate()
        wrapper = CampaignBudgetedDispatchExecutor(
            delegate, self.coordinator, run_key="explicit-calculator:A", execution_scope=recovery_execution_scope(self.authorization),
            recovery_authorization=self.reconciliation, execution_authorization=self.authorization, now_provider=lambda: self.now,
        )
        with self.assertRaisesRegex(CampaignBudgetExceeded, "revoked"):
            wrapper.prepare_request(role_id="adversarial_verifier", task_id="adversarial_verify", tier="high_reasoning", attempt=1, inputs={}, task_context={})
        self.assertEqual((before, 0), (self.coordinator.counts()["total"], delegate.executed))

    # -- preflight ------------------------------------------------------------
    def test_recovery_preflight_authorizes_only_the_complete_active_configuration(self):
        self.assertTrue(recovery_execution_preflight(self.env(), self.db, now=self.now)["recovery_execution_authorized"])
        key_removed = self.env()
        del key_removed["OPENAI_API_KEY"]
        no_spend = self.env()
        del no_spend[SPEND_AUTHORIZATION_ENV]
        no_reconciliation = self.env()
        del no_reconciliation[RECOVERY_AUTHORIZATION_ENV]
        no_execution = self.env()
        del no_execution[RECOVERY_EXECUTION_AUTHORIZATION_ENV]
        cases = (
            ("credentials", key_removed, self.db),
            ("finite non-negative", no_spend, self.db),
            ("persistent --campaign-db", self.env(), None),
            (RECOVERY_AUTHORIZATION_ENV, no_reconciliation, self.db),
            (RECOVERY_EXECUTION_AUTHORIZATION_ENV, no_execution, self.db),
            ("legacy", self.env(**{RECOVERY_EXECUTION_ENV: "1"}), self.db),
            ("cannot compose", self.env(**{AUTHORIZATION_ENV: "1"}), self.db),
            ("service_tier=default", self.env(AQP_OPENAI_SERVICE_TIER="auto"), self.db),
            ("pricing", self.env(AQP_OPENAI_PRICING_JSON="{}"), self.db),
            ("persisted reconciliation binding", self.env(dataclasses.replace(self.authorization, rubric_hash="1" * 64)), self.db),
        )
        for message, env, db in cases:
            with self.subTest(message):
                check = recovery_execution_preflight(env, db, now=self.now)
                self.assertFalse(check["recovery_execution_authorized"])
                self.assertIn(message, " ".join(check["recovery_execution_errors"]))
                self.assertFalse(check["campaign_authorization_used"])

    def test_recovery_preflight_requires_the_v3_migration(self):
        db = Path(self.temp.name) / "no-v3.db"
        coordinator = CampaignCoordinator(db)
        coordinator.register_run(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired")
        coordinator.dispatched(coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1))
        coordinator.record_reconciliation(self.reconciliation)
        coordinator.close()
        check = recovery_execution_preflight(self.env(), db, now=self.now)
        self.assertFalse(check["recovery_execution_authorized"])
        self.assertIn("authorization-v3 migration", " ".join(check["recovery_execution_errors"]))

    def test_recovery_preflight_reports_revoked_and_expired_states(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        self.assertEqual("ACTIVE", recovery_execution_preflight(self.env(), self.db, now=self.now)["authorization_persistent_state"])
        expired = recovery_execution_preflight(self.env(), self.db, now=self.now + timedelta(minutes=60))
        self.assertFalse(expired["recovery_execution_authorized"])
        self.assertIn("expired", " ".join(expired["recovery_execution_errors"]))
        self.revoke()
        revoked = recovery_execution_preflight(self.env(), self.db, now=self.now)
        self.assertEqual("REVOKED", revoked["authorization_persistent_state"])
        self.assertFalse(revoked["recovery_execution_authorized"])

    def test_recovery_preflight_reports_active_and_consumed_states(self):
        self.coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        self.assertEqual("ACTIVE", recovery_execution_preflight(self.env(), self.db, now=self.now)["authorization_persistent_state"])
        replacement = self.register_and_reserve_linked_after_registration()
        self.coordinator.consume_and_dispatch(replacement, self.authorization, now=self.now)
        consumed = recovery_execution_preflight(self.env(), self.db, now=self.now)
        self.assertEqual("CONSUMED", consumed["authorization_persistent_state"])
        self.assertFalse(consumed["recovery_execution_authorized"])
        self.assertIn("consumed", " ".join(consumed["recovery_execution_errors"]))

    def register_and_reserve_linked_after_registration(self):
        replacement = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.reconciliation)
        self.coordinator.link_replacement(self.reconciliation, replacement)
        return replacement

    def test_recovery_preflight_refuses_state_with_the_wrong_schema_generation(self):
        # A database that has only the v1 reconciliation schema must not accept a recovery authorization.
        db = Path(self.temp.name) / "v1.db"
        connection = sqlite3.connect(db)
        connection.executescript(
            "CREATE TABLE campaign_runs(run_key TEXT PRIMARY KEY,case_id TEXT NOT NULL,arm TEXT NOT NULL,run_kind TEXT NOT NULL,status TEXT NOT NULL,report_json TEXT);"
            "CREATE TABLE call_reservations(reservation_key TEXT PRIMARY KEY,run_key TEXT NOT NULL,role_id TEXT NOT NULL,tier TEXT NOT NULL,attempt INTEGER NOT NULL,status TEXT NOT NULL,estimated_cost REAL);"
        )
        connection.execute("INSERT INTO campaign_runs VALUES('explicit-calculator:A','explicit-calculator','A','paired','PENDING',NULL)")
        connection.execute("INSERT INTO call_reservations VALUES('explicit-calculator:A:adversarial_verifier:1','explicit-calculator:A','adversarial_verifier','high_reasoning',1,'DISPATCHED',NULL)")
        connection.commit()
        connection.close()
        apply_recovery_migration(db, approval_reference="approved-v1", human_actor="test-human")
        check = campaign_preflight(self.env(), campaign_db_path=db)
        self.assertIn("recovery authorization requires the reviewed reconciliation-limits-v2 schema", check["execution_errors"])
        with self.assertRaisesRegex(CampaignBudgetExceeded, "limits-v2"):
            CampaignCoordinator(db)

    def test_unreconciled_database_keeps_the_original_total_ceiling_even_with_recovery_configured(self):
        db = Path(self.temp.name) / "over.db"
        seed_reservations(db, finalized(economy=4, standard=10, high_reasoning=16))
        check = campaign_preflight(self.env(), campaign_db_path=db)
        self.assertIn("persistent campaign accounting exceeds the total call ceiling", check["execution_errors"])


class RecoveryReconciliationGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "c.db"
        self.coordinator = CampaignCoordinator(self.db)
        self.addCleanup(self.coordinator.close)
        self.coordinator.register_run(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired")
        self.original = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1)
        self.authorization = recovery_authorization(**recovery_binding_preview())

    def reconcile(self):
        self.coordinator.dispatched(self.original)
        self.coordinator.record_reconciliation(self.authorization)

    def test_only_a_dispatched_original_can_be_reconciled(self):
        with self.assertRaisesRegex(CampaignBudgetExceeded, "unresolved dispatched reservation"):
            self.coordinator.record_reconciliation(self.authorization)
        self.assertEqual(0, self.coordinator.connection.execute("SELECT COUNT(*) FROM campaign_reconciliations").fetchone()[0])

    def test_reconciliation_must_match_the_persisted_attempt(self):
        self.coordinator.connection.execute("UPDATE call_reservations SET status='DISPATCHED',tier='standard' WHERE reservation_key=?", (self.original,))
        self.coordinator.connection.commit()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "does not match the persisted attempt"):
            self.coordinator.record_reconciliation(self.authorization)

    def test_replacement_requires_the_exact_persisted_human_decision(self):
        self.reconcile()
        for change in ({"approval_reference": "other"}, {"human_actor": "other"}, {"decision_timestamp": "2026-09-02T00:00:00+00:00"}, {"blinded_input_hash": "9" * 64}, {"rubric_hash": "8" * 64}):
            with self.subTest(change), self.assertRaisesRegex(CampaignBudgetExceeded, "persisted human decision"):
                self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=dataclasses.replace(self.authorization, **change))
        with self.assertRaisesRegex(CampaignBudgetExceeded, "persisted human reconciliation"):
            self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=dataclasses.replace(self.authorization, reconciliation_id="unrecorded"))

    def test_replacement_link_requires_the_exact_prepared_attempt_and_is_single(self):
        self.reconcile()
        replacement = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.authorization)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "exact prepared reserved attempt"):
            self.coordinator.link_replacement(self.authorization, self.original)  # DISPATCHED, not RESERVED
        self.coordinator.connection.execute("INSERT INTO call_reservations VALUES('stray','explicit-calculator:A','intake_analyst','economy',1,'RESERVED',NULL)")
        self.coordinator.connection.commit()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "exact prepared reserved attempt"):
            self.coordinator.link_replacement(self.authorization, "stray")  # wrong role/tier
        self.coordinator.link_replacement(self.authorization, replacement)
        self.coordinator.link_replacement(self.authorization, replacement)  # idempotent for the same key
        self.coordinator.connection.execute("INSERT INTO call_reservations VALUES('second','explicit-calculator:A','adversarial_verifier','high_reasoning',1,'RESERVED',NULL)")
        self.coordinator.connection.commit()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "only one linked replacement"):
            self.coordinator.link_replacement(self.authorization, "second")
        self.assertEqual([replacement], [row[0] for row in self.coordinator.connection.execute("SELECT replacement_reservation_key FROM campaign_replacement_links")])

    def test_resume_refuses_unsafe_linked_replacement_states_and_foreign_authorizations(self):
        self.reconcile()
        replacement = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.authorization)
        self.coordinator.link_replacement(self.authorization, replacement)
        self.coordinator.dispatched(replacement)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "not safely resumable"):
            self.coordinator.resume_or_register(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired", recovery_authorization=self.authorization)
        self.coordinator.register_run(run_key="planned-vs-implemented:A", case_id="planned-vs-implemented", arm="A", run_kind="paired")
        other = self.coordinator.reserve(run_key="planned-vs-implemented:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1)
        self.coordinator.dispatched(other)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "different campaign run"):
            self.coordinator.resume_or_register(run_key="planned-vs-implemented:A", case_id="planned-vs-implemented", arm="A", run_kind="paired", recovery_authorization=self.authorization)

    def test_recovery_run_is_capped_at_original_replacement_and_one_repair(self):
        self.reconcile()
        replacement = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.authorization)
        self.coordinator.link_replacement(self.authorization, replacement)
        self.coordinator.dispatched(replacement)
        self.coordinator.finalize(replacement, .01)
        repair = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=2, recovery_authorization=self.authorization)
        self.assertTrue(repair.endswith(":2"))
        for attempt in (3, 4):
            with self.assertRaisesRegex(CampaignBudgetExceeded, "per-run or per-role"):
                self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=attempt, recovery_authorization=self.authorization)
        self.assertEqual(3, self.coordinator.connection.execute("SELECT COUNT(*) FROM call_reservations WHERE run_key='explicit-calculator:A'").fetchone()[0])


class RecoveryRunnerRefusalTests(unittest.TestCase):
    """run_authorized_recovery must stop before any provider call or reservation."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "campaign.db"
        self.now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
        self.reconciliation = recovery_authorization(**recovery_binding_preview())
        coordinator = CampaignCoordinator(self.db)
        coordinator.register_run(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired")
        coordinator.dispatched(coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1))
        coordinator.record_reconciliation(self.reconciliation)
        coordinator.close()
        apply_recovery_authorization_migration(self.db, approval_reference="approved-auth-v3", human_actor="test-human")
        self.authorization = recovery_execution_authorization(reconciliation=self.reconciliation, now=self.now)
        self.calls = []

    def tearDown(self):
        self.temp.cleanup()

    def env(self, authorization=None, **overrides):
        authorization = authorization or self.authorization
        env = campaign_env(**{
            RECOVERY_AUTHORIZATION_ENV: json.dumps(self.reconciliation.__dict__),
            RECOVERY_EXECUTION_AUTHORIZATION_ENV: json.dumps(authorization.__dict__),
        })
        env.update(overrides)
        return env

    def snapshot(self):
        connection = sqlite3.connect(self.db)
        try:
            return (
                connection.execute("SELECT reservation_key,status,estimated_cost FROM call_reservations ORDER BY reservation_key").fetchall(),
                connection.execute("SELECT event_type,reservation_key FROM recovery_authorization_events ORDER BY event_id").fetchall(),
                connection.execute("SELECT COUNT(*) FROM campaign_replacement_links").fetchone()[0],
                connection.execute("SELECT authorization_id,payload_hash FROM recovery_execution_authorizations ORDER BY authorization_id").fetchall(),
                connection.execute("SELECT run_key,status,report_json FROM campaign_runs ORDER BY run_key").fetchall(),
            )
        finally:
            connection.close()

    def run_recovery(self, env, **kwargs):
        return run_authorized_recovery(campaign_db_path=self.db, environ=env, provider_factory=lambda config: self.calls.append(config), now_provider=lambda: self.now, **kwargs)

    def assert_refused(self, env, pattern, *, expected_events=()):
        before = self.snapshot()
        with self.assertRaisesRegex(CampaignBudgetExceeded, pattern):
            self.run_recovery(env)
        self.assertEqual([], self.calls, "provider must not be constructed")
        after = self.snapshot()
        self.assertEqual(before[0], after[0], "no reservation may change")
        self.assertEqual(before[2], after[2], "no replacement link may be created")
        self.assertEqual(before[3], after[3], "no authorization may be registered")
        self.assertEqual(before[4], after[4], "no campaign run may change")
        self.assertEqual(list(expected_events), [event for event, _ in after[1]])

    def with_registered(self):
        coordinator = CampaignCoordinator(self.db)
        try:
            coordinator.register_execution_authorization(self.authorization, self.reconciliation, now=self.now)
        finally:
            coordinator.close()

    def test_expired_authorization_is_refused_despite_headroom(self):
        expired = recovery_execution_authorization(reconciliation=self.reconciliation, now=self.now, issued_at=(self.now - timedelta(minutes=60)).isoformat(), expires_at=self.now.isoformat())
        self.assert_refused(self.env(expired), "expired")

    def test_revoked_authorization_is_refused_despite_headroom(self):
        self.with_registered()
        coordinator = CampaignCoordinator(self.db)
        try:
            coordinator.revoke_execution_authorization(self.authorization.authorization_id, actor="test-human", reference_or_reason="stop", occurred_at=self.now.isoformat(), now=self.now)
        finally:
            coordinator.close()
        self.assert_refused(self.env(), "revoked", expected_events=("REVOKED",))

    def test_consumed_authorization_is_refused_despite_headroom(self):
        self.with_registered()
        coordinator = CampaignCoordinator(self.db)
        try:
            replacement = coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1, recovery_authorization=self.reconciliation)
            coordinator.link_replacement(self.reconciliation, replacement)
            coordinator.consume_and_dispatch(replacement, self.authorization, now=self.now)
        finally:
            coordinator.close()
        before = self.snapshot()
        self.assertEqual(2, len(before[0]))
        self.assert_refused(self.env(), "consumed|already complete|manual review", expected_events=("CONSUMED",))

    def test_missing_authorization_or_credentials_or_flag_conflict_are_refused(self):
        env = self.env()
        del env[RECOVERY_EXECUTION_AUTHORIZATION_ENV]
        self.assert_refused(env, RECOVERY_EXECUTION_AUTHORIZATION_ENV)
        env = self.env()
        del env[RECOVERY_AUTHORIZATION_ENV]
        self.assert_refused(env, RECOVERY_AUTHORIZATION_ENV)
        no_key = self.env()
        del no_key["OPENAI_API_KEY"]
        self.assert_refused(no_key, "credentials")
        self.assert_refused(self.env(**{AUTHORIZATION_ENV: "1"}), "cannot compose")
        self.assert_refused(self.env(**{RECOVERY_EXECUTION_ENV: "1"}), "legacy")

    def test_recovery_is_refused_when_the_token_estimator_is_unavailable(self):
        with estimator_patch(False):
            check = recovery_execution_preflight(self.env(), self.db, now=self.now)
            self.assertFalse(check["recovery_execution_authorized"])
            self.assertIn("tiktoken estimator is unavailable", check["recovery_execution_errors"])
            self.assert_refused(self.env(), "tiktoken estimator is unavailable")

    def test_non_finite_or_malformed_spend_is_refused_by_recovery_preflight_and_dispatch_guard(self):
        for value in ("nan", "NaN", "inf", "-inf", "-1", "abc"):
            with self.subTest(value=value):
                env = self.env(**{SPEND_AUTHORIZATION_ENV: value})
                check = recovery_execution_preflight(env, self.db, now=self.now)
                self.assertFalse(check["recovery_execution_authorized"])
                self.assertIn("finite non-negative", " ".join(check["recovery_execution_errors"]))
                self.assertIsNone(check["authorized_spend_ceiling"])
                self.assert_refused(env, "finite non-negative")
        # Dispatch guard: the value turns non-finite after preflight passed.
        for value in ("nan", "inf", "-inf", "abc"):
            with self.subTest(guard=value):
                env = self.env()
                with Spy() as spy:
                    run_authorized_recovery(
                        campaign_db_path=self.db, environ=env, now_provider=lambda: self.now,
                        provider_factory=lambda config: CampaignOfflineProvider(config),
                    )
                env[SPEND_AUTHORIZATION_ENV] = value
                with self.assertRaisesRegex(CampaignBudgetExceeded, "recovery dispatch guard refused.*finite non-negative"):
                    spy.guard()
                self.tearDown(); self.setUp()

    def test_execution_authorization_bound_to_another_input_is_refused(self):
        other = dataclasses.replace(self.authorization, rubric_hash="1" * 64)
        self.assert_refused(self.env(other), "persisted reconciliation binding")

    def test_recovery_refuses_when_the_reconciled_input_hash_is_not_the_reproducible_one(self):
        # A reconciliation recorded with an arbitrary blinded-input hash cannot be executed.
        stale = recovery_authorization()
        db = Path(self.temp.name) / "stale.db"
        coordinator = CampaignCoordinator(db)
        coordinator.register_run(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired")
        coordinator.dispatched(coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1))
        coordinator.record_reconciliation(stale)
        coordinator.close()
        apply_recovery_authorization_migration(db, approval_reference="approved-auth-v3", human_actor="test-human")
        execution = recovery_execution_authorization(reconciliation=stale, now=self.now)
        env = campaign_env(**{RECOVERY_AUTHORIZATION_ENV: json.dumps(stale.__dict__), RECOVERY_EXECUTION_AUTHORIZATION_ENV: json.dumps(execution.__dict__)})
        with self.assertRaisesRegex(CampaignBudgetExceeded, "differs from the human-authorized binding"):
            run_authorized_recovery(campaign_db_path=db, environ=env, provider_factory=lambda config: self.calls.append(config), now_provider=lambda: self.now)
        self.assertEqual([], self.calls)
        connection = sqlite3.connect(db)
        try:
            self.assertEqual(0, connection.execute("SELECT COUNT(*) FROM recovery_authorization_events").fetchone()[0])
            self.assertEqual(1, connection.execute("SELECT COUNT(*) FROM call_reservations").fetchone()[0])
        finally:
            connection.close()

    def test_recovery_dispatch_guard_rechecks_expiry_flag_and_credentials(self):
        env = self.env()
        clock = {"now": self.now}
        with Spy() as spy:
            run_authorized_recovery(
                campaign_db_path=self.db, environ=env, now_provider=lambda: clock["now"],
                provider_factory=lambda config: CampaignOfflineProvider(config),
            )
        self.assertIsNotNone(spy.guard)
        clock["now"] = self.now + timedelta(minutes=61)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "expired"):
            spy.guard()
        clock["now"] = self.now
        env[AUTHORIZATION_ENV] = "1"
        with self.assertRaisesRegex(CampaignBudgetExceeded, "changed before dispatch"):
            spy.guard()
        del env[AUTHORIZATION_ENV]
        key = env.pop("OPENAI_API_KEY")
        with self.assertRaisesRegex(CampaignBudgetExceeded, "changed before dispatch"):
            spy.guard()
        env["OPENAI_API_KEY"] = key
        env[RECOVERY_EXECUTION_ENV] = "1"
        with self.assertRaisesRegex(CampaignBudgetExceeded, "changed before dispatch"):
            spy.guard()

    def test_static_state_changed_after_preflight_is_refused_by_the_dispatch_guard(self):
        for name, change in (("service tier", {"AQP_OPENAI_SERVICE_TIER": "auto"}), ("spend", {SPEND_AUTHORIZATION_ENV: "1.00"})):
            with self.subTest(name):
                env = self.env()
                holder = {}

                def factory(config):
                    env.update(change)  # state changes after preflight, before the first dispatch
                    holder["provider"] = CampaignOfflineProvider(config)
                    return holder["provider"]

                with tempfile.TemporaryDirectory() as directory:
                    db = Path(directory) / "campaign.db"
                    db.write_bytes(self.db.read_bytes())
                    with Spy() as spy:
                        result = run_authorized_recovery(campaign_db_path=db, environ=env, provider_factory=factory, now_provider=lambda: self.now)
                    self.assertIn("terminal_failure", result)
                    self.assertEqual([], holder["provider"].requests, "provider must not be called")
                    with self.assertRaisesRegex(CampaignBudgetExceeded, "recovery dispatch guard refused"):
                        spy.guard()
                    connection = sqlite3.connect(db)
                    try:
                        statuses = {row[0]: row[1] for row in connection.execute("SELECT reservation_key,status FROM call_reservations")}
                        events = connection.execute("SELECT COUNT(*) FROM recovery_authorization_events").fetchone()[0]
                    finally:
                        connection.close()
                    self.assertEqual("DISPATCHED", statuses["explicit-calculator:A:adversarial_verifier:1"])
                    replacement = [status for key, status in statuses.items() if ":replacement:" in key]
                    self.assertNotIn("DISPATCHED", replacement)
                    self.assertNotIn("FINALIZED", replacement)
                    self.assertEqual(0, events, "authorization must not be consumed")
                env = self.env()

    def test_fresh_authorization_replay_after_a_failed_recovery_registers_nothing(self):
        class Failing(CampaignOfflineProvider):
            def execute(self, request):
                self.requests.append(request)
                raise RuntimeError("synthetic connection failure")

        run_authorized_recovery(campaign_db_path=self.db, environ=self.env(), provider_factory=lambda config: Failing(config), now_provider=lambda: self.now)
        later = self.now + timedelta(minutes=1)
        fresh = recovery_execution_authorization(reconciliation=self.reconciliation, now=later, authorization_id="recovery-execution-auth-002")
        before = self.snapshot()
        with self.assertRaises(CampaignBudgetExceeded):
            run_authorized_recovery(campaign_db_path=self.db, environ=self.env(fresh), provider_factory=lambda config: self.calls.append(config), now_provider=lambda: later)
        after = self.snapshot()
        self.assertEqual(1, len(after[3]))
        self.assertEqual(before, after)

    class InvalidThenFailing(CampaignOfflineProvider):
        """Replacement returns repairable invalid output; the repair then throws or the clock expires."""

        def __init__(self, config, *, mode, env=None):
            super().__init__(config)
            self.mode, self.env = mode, env

        def execute(self, request):
            self.requests.append(request)
            if request.attempt == 1:
                if self.mode == "refused":
                    self.env.pop("OPENAI_API_KEY", None)  # credentials vanish before the repair dispatches
                telemetry = ExecutionTelemetry(self.provider_id, self.config.resolve_model(request.model_tier), 7, request.attempt, 10, 5, 0, .002, 0, 4096, 32000, 100)
                return ExecutionResult("success", "offline_invalid_fixture", {"verifier_result": {}}, telemetry)
            raise RuntimeError("synthetic repair failure")

    def stored_run(self):
        connection = sqlite3.connect(self.db)
        try:
            status, report = connection.execute("SELECT status,report_json FROM campaign_runs WHERE run_key='explicit-calculator:A'").fetchone()
        finally:
            connection.close()
        return status, (json.loads(report) if report else None)

    def assert_snapshot(self, result):
        self.assertIn("terminal_failure", result)
        self.assertTrue(result["terminal_failure"]["failure_snapshot_persisted"])
        status, report = self.stored_run()
        self.assertEqual("PENDING", status, "the run is not completed, so recovery semantics are unchanged")
        self.assertEqual("RECOVERY_EXECUTION_FAILED", report["failure"]["classification"])
        first = report["result"]["telemetry"]["attempts"][0]
        self.assertEqual(("adversarial_verifier", 1, "high_reasoning"), (first["role_id"], first["attempt"], first["tier"]))
        self.assertEqual((10, 5, 7), (first["input_tokens"], first["output_tokens"], first["latency_ms"]))
        self.assertEqual("schema_validation_failed", first["final_task_outcome"])
        self.assertEqual("gpt-5.6-sol", first["model"])
        self.assertLess(len(json.dumps(report).encode("utf-8")), tool.PERSISTED_REPORT_LIMIT_BYTES - 8_000)

    def test_failed_replacement_evidence_is_persisted_when_its_repair_throws(self):
        result = run_authorized_recovery(campaign_db_path=self.db, environ=self.env(), provider_factory=lambda config: self.InvalidThenFailing(config, mode="throws"), now_provider=lambda: self.now)
        self.assert_snapshot(result)

    def test_failed_replacement_evidence_is_persisted_when_its_repair_is_refused_before_dispatch(self):
        env = self.env()
        providers = []

        def factory(config):
            providers.append(self.InvalidThenFailing(config, mode="refused", env=env))
            return providers[0]

        result = run_authorized_recovery(campaign_db_path=self.db, environ=env, provider_factory=factory, now_provider=lambda: self.now)
        self.assert_snapshot(result)
        self.assertEqual([1], [request.attempt for request in providers[0].requests], "the repair was never dispatched")

    def test_the_snapshot_does_not_make_the_paid_recovery_replayable(self):
        result = run_authorized_recovery(campaign_db_path=self.db, environ=self.env(), provider_factory=lambda config: self.InvalidThenFailing(config, mode="throws"), now_provider=lambda: self.now)
        self.assert_snapshot(result)
        before = (self.snapshot(), self.stored_run())
        later = self.now + timedelta(minutes=1)
        fresh = recovery_execution_authorization(reconciliation=self.reconciliation, now=later, authorization_id="recovery-execution-auth-002")
        replayed = []
        with self.assertRaises(CampaignBudgetExceeded):
            run_authorized_recovery(campaign_db_path=self.db, environ=self.env(fresh), provider_factory=lambda config: replayed.append(self.InvalidThenFailing(config, mode="throws")) or replayed[-1], now_provider=lambda: later)
        self.assertTrue(all(not provider.requests for provider in replayed), "no second dispatch")
        self.assertEqual(before, (self.snapshot(), self.stored_run()))

    def test_a_dispatch_failure_is_never_retried_and_consumes_the_authorization(self):
        class Failing(CampaignOfflineProvider):
            def execute(self, request):
                self.requests.append(request)
                raise RuntimeError("synthetic connection failure")

        holder = {}

        def factory(config):
            holder["provider"] = Failing(config)
            return holder["provider"]

        result = run_authorized_recovery(campaign_db_path=self.db, environ=self.env(), provider_factory=factory, now_provider=lambda: self.now)
        self.assertEqual("RECOVERY_SCOPE_COMPLETE", result["completion_reason"])
        self.assertIn("terminal_failure", result)
        self.assertEqual(1, len(holder["provider"].requests))
        reservations, events, links, *_ = self.snapshot()
        self.assertEqual(("explicit-calculator:A:adversarial_verifier:1:replacement:1", "DISPATCHED"), reservations[1][:2])
        self.assertEqual(["CONSUMED"], [event for event, _ in events])
        self.assertEqual(1, links)
        with self.assertRaises(CampaignBudgetExceeded):
            run_authorized_recovery(campaign_db_path=self.db, environ=self.env(), provider_factory=factory, now_provider=lambda: self.now)
        self.assertEqual(1, len(holder["provider"].requests))

    def test_runtime_issued_repair_is_granted_consumed_and_audited(self):
        class RepairingVerifier(CampaignOfflineProvider):
            def execute(self, request):
                if request.role_id == "adversarial_verifier" and request.attempt == 1:
                    self.requests.append(request)
                    telemetry = ExecutionTelemetry(self.provider_id, self.config.resolve_model(request.model_tier), 1, request.attempt, 10, 5, 0, .002, 0, 4096, 32000, 100)
                    return ExecutionResult("success", "offline_invalid_fixture", {"verifier_result": {}}, telemetry)
                return super().execute(request)

        holder = {}

        def factory(config):
            holder["provider"] = RepairingVerifier(config)
            return holder["provider"]

        result = run_authorized_recovery(campaign_db_path=self.db, environ=self.env(), provider_factory=factory, now_provider=lambda: self.now)
        self.assertEqual("RECOVERY_SCOPE_COMPLETE", result["completion_reason"])
        self.assertEqual([1, 2], [request.attempt for request in holder["provider"].requests])
        reservations, events, *_ = self.snapshot()
        self.assertEqual(["CONSUMED", "REPAIR_GRANTED", "REPAIR_CONSUMED"], [event for event, _ in events])
        self.assertEqual(
            {"explicit-calculator:A:adversarial_verifier:1": "DISPATCHED", "explicit-calculator:A:adversarial_verifier:1:replacement:1": "FINALIZED", "explicit-calculator:A:adversarial_verifier:2": "FINALIZED"},
            {key: status for key, status, _ in reservations},
        )
        self.assertEqual([], result["campaign"]["out_of_scope_executions"])
        self.assertEqual("pending", result["run"]["result"]["gate"]["status"])


class GateDispositionGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "campaign.db"
        coordinator = CampaignCoordinator(self.db)
        for index, case in enumerate(("explicit-calculator", "conflicting-rounding", "planned-vs-implemented")):
            run_key = f"{case}:A"
            coordinator.register_run(run_key=run_key, case_id=case, arm="A", run_kind="paired")
            coordinator.complete_run(run_key, self.report(case, f"gate-{index}"))
        coordinator.register_run(run_key="explicit-calculator:B", case_id="explicit-calculator", arm="B", run_kind="paired")
        coordinator.close()
        apply_recovery_authorization_migration(self.db, approval_reference="auth-v3", human_actor="test-human")
        apply_gate_disposition_migration(self.db, approval_reference="gate-v4", human_actor="test-human")
        self.coordinator = CampaignCoordinator(self.db)
        self.addCleanup(self.coordinator.close)

    @staticmethod
    def report(case, gate_id, *, state="AWAITING_HUMAN", status="pending", scenario=None, arm="A"):
        return {
            "scenario": scenario or case, "unblinded_arm": arm,
            "result": {
                "workflow": {"state": state, "current_node": "qa_signoff", "run_id": "runtime"},
                "gate": {"gate_id": gate_id, "gate_type": "qa_signoff", "status": status, "evidence": {"verifier_result": {"artifact_id": "a", "content_hash": "a" * 64}}},
                "adversarial_verifier": {"verdict": "INSUFFICIENT_EVIDENCE"},
            },
        }

    def disposition(self, run_key, **overrides):
        value = {
            **self.coordinator.gate_disposition_binding(run_key), "human_actor": "test-human", "decision": "APPROVE",
            "rationale": "Reviewed.", "decision_reference": f"ref-{run_key}", "decided_at": "2026-09-04T12:00:00+00:00",
        }
        value.update(overrides)
        return CampaignGateDisposition(**value)

    def test_each_decision_maps_to_its_effective_state_and_authorizes_nothing(self):
        expected = {"APPROVE": "HUMAN_APPROVED", "NEEDS_REWORK": "REWORK_REQUIRED", "REJECT": "REJECTED"}
        for (run_key, decision), state in zip((("explicit-calculator:A", "APPROVE"), ("conflicting-rounding:A", "NEEDS_REWORK"), ("planned-vs-implemented:A", "REJECT")), expected.values()):
            self.assertEqual("AWAITING_HUMAN", self.coordinator.effective_gate_state(run_key)["effective_workflow_state"])
            self.coordinator.record_gate_disposition(self.disposition(run_key, decision=decision))
            effective = self.coordinator.effective_gate_state(run_key)
            self.assertEqual(expected[decision], effective["effective_workflow_state"])
            self.assertEqual(state, effective["effective_workflow_state"])
            self.assertIs(False, effective["rework_execution_authorized"])
            self.assertIs(False, effective["provider_execution_authorized"])
        self.assertEqual(0, self.coordinator.counts()["total"])

    def test_disposition_field_validation(self):
        base = self.disposition("explicit-calculator:A")
        base.validate()
        bad = {
            "decision": "MAYBE", "stored_gate_status": "approved", "workflow_state": "RUNNING",
            "gate_evidence_hash": "A" * 64, "report_snapshot_hash": "a" * 63, "verifier_snapshot_hash": None,
            "gate_id": " ", "human_actor": "", "rationale": " ", "decision_reference": "",
        }
        for name, value in bad.items():
            with self.subTest(name), self.assertRaises(CampaignBudgetExceeded):
                dataclasses.replace(base, **{name: value}).validate()

    def test_binding_requires_a_completed_pending_gate_with_consistent_identity(self):
        with self.assertRaisesRegex(CampaignBudgetExceeded, "completed immutable campaign snapshot"):
            self.coordinator.gate_disposition_binding("explicit-calculator:B")
        with self.assertRaisesRegex(CampaignBudgetExceeded, "completed immutable campaign snapshot"):
            self.coordinator.gate_disposition_binding("unknown:run")
        connection = self.coordinator.connection
        connection.execute("DROP TRIGGER campaign_runs_report_json_immutable")
        for state, status, scenario, message in (
            ("COMPLETE", "pending", None, "pending human gate"),
            ("AWAITING_HUMAN", "approved", None, "pending human gate"),
            ("AWAITING_HUMAN", "pending", "other-case", "conflicts with its run record"),
        ):
            with self.subTest(state=state, status=status, scenario=scenario):
                report = self.report("explicit-calculator", "gate-0", state=state, status=status, scenario=scenario)
                connection.execute("UPDATE campaign_runs SET report_json=? WHERE run_key='explicit-calculator:A'", (json.dumps(report, sort_keys=True, separators=(",", ":")),))
                connection.commit()
                with self.assertRaisesRegex(CampaignBudgetExceeded, message):
                    self.coordinator.gate_disposition_binding("explicit-calculator:A")
        connection.execute("UPDATE campaign_runs SET report_json='not json' WHERE run_key='explicit-calculator:A'")
        connection.commit()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "durable gate evidence"):
            self.coordinator.gate_disposition_binding("explicit-calculator:A")

    def test_effective_state_rejects_a_second_disposition_row_after_index_bypass(self):
        run_key = "explicit-calculator:A"
        self.coordinator.record_gate_disposition(self.disposition(run_key))
        connection = self.coordinator.connection
        connection.execute("DROP INDEX campaign_gate_dispositions_run")
        row = dict(connection.execute("SELECT * FROM campaign_gate_dispositions").fetchone())
        row.update(gate_id="forged-gate", decision="REJECT", decision_reference="forged-ref")
        connection.execute(f"INSERT INTO campaign_gate_dispositions({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
        connection.commit()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "conflicting gate dispositions"):
            self.coordinator.effective_gate_state(run_key)

    def test_a_gate_receives_at_most_one_disposition_and_failed_attempts_leave_no_record(self):
        run_key = "explicit-calculator:A"
        with self.assertRaisesRegex(CampaignBudgetExceeded, "does not match"):
            self.coordinator.record_gate_disposition(self.disposition(run_key, report_snapshot_hash="0" * 64))
        self.assertEqual(0, self.coordinator.connection.execute("SELECT COUNT(*) FROM campaign_gate_dispositions").fetchone()[0])
        self.coordinator.record_gate_disposition(self.disposition(run_key))
        with self.assertRaisesRegex(CampaignBudgetExceeded, "append-only"):
            self.coordinator.record_gate_disposition(self.disposition(run_key, decision="REJECT", decision_reference="other-ref"))
        self.assertEqual(["APPROVE"], [row[0] for row in self.coordinator.connection.execute("SELECT decision FROM campaign_gate_dispositions")])

    def test_recording_requires_the_reviewed_v4_schema(self):
        db = Path(self.temp.name) / "no-v4.db"
        coordinator = CampaignCoordinator(db)
        try:
            coordinator.register_run(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired")
            coordinator.complete_run("explicit-calculator:A", self.report("explicit-calculator", "gate-0"))
            binding = coordinator.gate_disposition_binding("explicit-calculator:A")
            disposition = CampaignGateDisposition(**binding, human_actor="test-human", decision="APPROVE", rationale="r", decision_reference="x", decided_at="2026-09-04T12:00:00+00:00")
            with self.assertRaises(CampaignBudgetExceeded):
                coordinator.record_gate_disposition(disposition)
        finally:
            coordinator.close()


class RepairGrantDecisionTests(unittest.TestCase):
    """Only a repairable validation failure of the replacement may open the single repair attempt."""

    INPUTS = {"qa_intake": {"summary": "bounded"}}
    WORKFLOW = {"workflow_id": "qa-three-tier-demo", "node_id": "adversarial_verify", "input_evidence_manifest": []}

    def run_replacement(self, result):
        digest = tool.hashlib.sha256(json.dumps(blinded_verifier_context(inputs=self.INPUTS, workflow_context=self.WORKFLOW), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        now = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "campaign.db"
            setup = CampaignCoordinator(db)
            setup.register_run(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired")
            setup.dispatched(setup.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=1))
            reconciliation = recovery_authorization(blinded_input_hash=digest)
            setup.record_reconciliation(reconciliation)
            setup.close()
            apply_recovery_authorization_migration(db, approval_reference="approved-auth-v3", human_actor="test-human")
            execution = recovery_execution_authorization(reconciliation=reconciliation, now=now)
            coordinator = CampaignCoordinator(db)
            try:
                coordinator.register_execution_authorization(execution, reconciliation, now=now)

                class Delegate(_Delegate):
                    def execute(self, **kwargs):
                        self.executed += 1
                        return result

                scope = recovery_execution_scope(execution)
                wrapper = CampaignBudgetedDispatchExecutor(
                    Delegate(), coordinator, run_key="explicit-calculator:A", execution_scope=scope,
                    recovery_authorization=reconciliation, execution_authorization=execution, now_provider=lambda: now,
                )
                kwargs = {"role_id": "adversarial_verifier", "task_id": "adversarial_verify", "tier": "high_reasoning", "attempt": 1, "inputs": self.INPUTS, "task_context": {"workflow_context": self.WORKFLOW}}
                wrapper.prepare_request(**kwargs)
                wrapper.execute(**kwargs)
                events = [row[0] for row in coordinator.connection.execute("SELECT event_type FROM recovery_authorization_events ORDER BY event_id")]
                return events, scope.repair_authorized_from
            finally:
                coordinator.close()

    def test_repairable_schema_failure_opens_exactly_one_repair_grant(self):
        events, source = self.run_replacement({"outcome": "failure", "reason_code": "schema_validation_failed", "telemetry": {"estimated_cost": .01}})
        self.assertEqual(["CONSUMED", "REPAIR_GRANTED"], events)
        self.assertIsNotNone(source)
        events, source = self.run_replacement({"outcome": "failure", "reason_code": "semantic_validation_failed", "semantic_validation": {"repairable": True}, "telemetry": {"estimated_cost": .01}})
        self.assertEqual(["CONSUMED", "REPAIR_GRANTED"], events)

    def test_non_repairable_or_non_validation_failures_never_open_a_repair(self):
        for name, result in (
            ("non-repairable semantic failure", {"outcome": "failure", "reason_code": "semantic_validation_failed", "semantic_validation": {"repairable": False}, "telemetry": {"estimated_cost": .01}}),
            ("semantic failure without repairability", {"outcome": "failure", "reason_code": "semantic_validation_failed", "semantic_validation": None, "telemetry": {"estimated_cost": .01}}),
            ("provider error", {"outcome": "failure", "reason_code": "provider_error", "telemetry": {"estimated_cost": .01}}),
            ("success", {"outcome": "success", "reason_code": "ok", "telemetry": {"estimated_cost": .01}}),
        ):
            with self.subTest(name):
                events, source = self.run_replacement(result)
                self.assertEqual(["CONSUMED"], events)
                self.assertIsNone(source)


class CoordinatorOpenGuardTests(unittest.TestCase):
    def test_existing_database_with_an_incomplete_base_schema_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "partial.db"
            connection = sqlite3.connect(db)
            connection.execute("CREATE TABLE call_reservations(reservation_key TEXT PRIMARY KEY)")
            connection.commit()
            connection.close()
            with self.assertRaisesRegex(CampaignBudgetExceeded, "incomplete base schema"):
                CampaignCoordinator(db)

    def test_existing_database_without_reviewed_migrations_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "base-only.db"
            connection = sqlite3.connect(db)
            connection.executescript(
                "CREATE TABLE campaign_runs(run_key TEXT PRIMARY KEY);"
                "CREATE TABLE call_reservations(reservation_key TEXT PRIMARY KEY);"
            )
            connection.close()
            with self.assertRaisesRegex(CampaignBudgetExceeded, "separately authorized recovery migration"):
                CampaignCoordinator(db)


class PrintedOutputSecrecyTests(unittest.TestCase):
    CANARY = "CANARY-SECRET-9f3a"

    def test_preflight_fields_are_an_allow_list_covering_everything_the_preflight_reports(self):
        check = campaign_preflight(flagged_env())
        self.assertEqual(set(check), set(tool.PUBLIC_PREFLIGHT_FIELDS) & set(check))
        self.assertEqual({"mystery": 1}.keys() & set(tool.public_preflight({**check, "mystery": 1})), set())

    def test_cli_output_never_contains_credentials_or_authorization_payloads(self):
        env = flagged_env(OPENAI_API_KEY=self.CANARY, AQP_UNRELATED_PASSWORD=self.CANARY)
        del env["OPENAI_API_KEY"]
        env["OPENAI_API_KEY"] = self.CANARY
        env[RECOVERY_AUTHORIZATION_ENV] = json.dumps({"human_actor": self.CANARY})
        for argv in (["--preflight-only"], ["--run"]):
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as directory:
                out = io.StringIO()
                with patch.dict("os.environ", env, clear=True), patch.object(
                    sys, "argv", ["three_tier_evaluation.py", *argv, "--campaign-db", str(Path(directory) / "c.db")]
                ), patch.object(tool, "OpenAIProvider") as provider, contextlib.redirect_stdout(out):
                    try:
                        campaign_main()
                    except SystemExit as exit_:
                        out.write(str(exit_))
                provider.assert_not_called()
                self.assertNotIn(self.CANARY, out.getvalue())
                self.assertIn("preflight", out.getvalue())

    def test_campaign_result_output_never_contains_credentials(self):
        env = flagged_env()
        env["OPENAI_API_KEY"] = self.CANARY
        with tempfile.TemporaryDirectory() as directory:
            result = run_authorized_campaign(campaign_db_path=Path(directory) / "c.db", environ=env, provider_factory=lambda config: CampaignOfflineProvider(config))
        printed = json.dumps(tool.public_campaign_result(result), sort_keys=True)
        self.assertNotIn(self.CANARY, printed)
        self.assertEqual(7, len(json.loads(printed)["runs"]))


class OutOfScopeRepairCleanStopTests(unittest.TestCase):
    """A runtime-issued repair outside the attempt plan stops the campaign cleanly, without dispatch."""

    class InvalidEconomyIntake(CampaignOfflineProvider):
        def execute(self, request):
            if request.role_id == "intake_analyst" and request.attempt == 1:
                self.requests.append(request)
                telemetry = ExecutionTelemetry(self.provider_id, self.config.resolve_model(request.model_tier), 1, request.attempt, 10, 5, 0, .002, 0, 4096, 32000, 100)
                return ExecutionResult("success", "offline_invalid_fixture", {"qa_intake": {}}, telemetry)
            return super().execute(request)

    def read(self, db):
        connection = sqlite3.connect(db)
        try:
            return {
                "reservations": connection.execute("SELECT reservation_key,status,estimated_cost FROM call_reservations ORDER BY rowid").fetchall(),
                "runs": connection.execute("SELECT run_key,status,report_json FROM campaign_runs ORDER BY rowid").fetchall(),
            }
        finally:
            connection.close()

    def test_economy_repair_is_refused_before_dispatch_and_the_campaign_stops_cleanly(self):
        providers = []

        def factory(config):
            providers.append(self.InvalidEconomyIntake(config))
            return providers[-1]

        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "campaign.db"
            result = run_authorized_campaign(campaign_db_path=db, environ=flagged_env(), provider_factory=factory)
            self.assertEqual("CAMPAIGN_STOPPED_OUT_OF_SCOPE_REPAIR", result["completion_reason"])
            intake_requests = [request for request in providers[0].requests if request.role_id == "intake_analyst"]
            self.assertEqual([1], [request.attempt for request in intake_requests], "exactly one intake request, no repair dispatch")
            state = self.read(db)
            failed = [(key, status, json.loads(report)) for key, status, report in state["runs"] if report and json.loads(report).get("run_status") == "FAILED_INCOMPLETE"]
            self.assertEqual(1, len(failed))
            run_key, status, report = failed[0]
            self.assertEqual("COMPLETED", status)
            self.assertEqual("OUT_OF_SCOPE_REPAIR_REFUSED", report["failure"]["classification"])
            self.assertEqual(2, report["failure"]["attempt"])
            # The paid attempt's evidence is snapshotted before the temporary runtime store is deleted.
            snapshot = report["result"]
            self.assertEqual(("RUNNING", "qa_intake"), (snapshot["workflow"]["state"], snapshot["workflow"]["current_node"]), "interrupted mid-run, not a finished one")
            attempts = snapshot["telemetry"]["attempts"]
            self.assertEqual(1, len(attempts))
            first = attempts[0]
            self.assertEqual(("intake_analyst", 1, "economy"), (first["role_id"], first["attempt"], first["tier"]))
            self.assertEqual((10, 5), (first["input_tokens"], first["output_tokens"]))
            self.assertIsNotNone(first["latency_ms"])
            self.assertEqual("schema_validation_failed", first["final_task_outcome"])
            self.assertEqual((1, 0), (first["repair_attempted"], first["repair_succeeded"]))
            self.assertEqual(1, snapshot["telemetry"]["provider_calls"])
            self.assertIn("detail_truncated", snapshot)
            self.assertLess(len(json.dumps(report).encode("utf-8")), tool.PERSISTED_REPORT_LIMIT_BYTES - 8_000)
            reservations = {key: (status, cost) for key, status, cost in state["reservations"]}
            self.assertEqual("FINALIZED", reservations[f"{run_key}:intake_analyst:1"][0])
            self.assertIsNotNone(reservations[f"{run_key}:intake_analyst:1"][1], "paid attempt cost stays accounted")
            self.assertNotIn(f"{run_key}:intake_analyst:2", reservations)
            self.assertNotIn("RESERVED", [status for status, _ in reservations.values()])
            self.assertLessEqual(len(reservations), tool.CAMPAIGN_MAX_CALLS)
            # No later run was started after the stop.
            self.assertEqual(run_key, state["runs"][-1][0])
            # Restart: recognised as a completed failed run; nothing is dispatched and nothing raises.
            restarted = []
            again = run_authorized_campaign(campaign_db_path=db, environ=flagged_env(), provider_factory=lambda config: restarted.append(CampaignOfflineProvider(config)) or restarted[-1])
            self.assertEqual("CAMPAIGN_STOPPED_OUT_OF_SCOPE_REPAIR", again["completion_reason"])
            self.assertEqual([], restarted[0].requests)
            self.assertEqual(state, self.read(db))

    def test_withdrawn_authority_aborts_instead_of_stopping_cleanly(self):
        for mode, message in (("flag", AUTHORIZATION_ENV), ("spend", "exceeds"), ("key", "credentials")):
            with self.subTest(mode):
                env = flagged_env()

                class Withdrawing(self.InvalidEconomyIntake):
                    def execute(self, request):
                        result = super().execute(request)
                        if request.role_id == "intake_analyst" and request.attempt == 1:
                            if mode == "flag":
                                env.pop(AUTHORIZATION_ENV, None)
                            elif mode == "spend":
                                env[SPEND_AUTHORIZATION_ENV] = "0.01"
                            else:
                                env.pop("OPENAI_API_KEY", None)
                        return result

                with tempfile.TemporaryDirectory() as directory:
                    db = Path(directory) / "campaign.db"
                    with self.assertRaisesRegex(CampaignBudgetExceeded, message):
                        run_authorized_campaign(campaign_db_path=db, environ=env, provider_factory=lambda config: Withdrawing(config))
                    state = self.read(db)
                    self.assertEqual([], [key for key, _, report in state["runs"] if report and "FAILED_INCOMPLETE" in report])
                    pending = [key for key, status, _ in state["runs"] if status == "PENDING"]
                    self.assertEqual(1, len(pending))
                    reservations = {key: status for key, status, _ in state["reservations"]}
                    self.assertEqual("FINALIZED", reservations[f"{pending[0]}:intake_analyst:1"])
                    self.assertNotIn(f"{pending[0]}:intake_analyst:2", reservations)
                    self.assertNotIn("RESERVED", reservations.values())

    def test_recovery_mode_scope_refusal_is_never_converted_to_a_clean_stop(self):
        execution = recovery_execution_authorization()
        with tempfile.TemporaryDirectory() as directory:
            coordinator = CampaignCoordinator(Path(directory) / "c.db")
            try:
                wrapper = CampaignBudgetedDispatchExecutor(_Delegate(), coordinator, run_key="explicit-calculator:A", execution_scope=recovery_execution_scope(execution))
                with self.assertRaises(tool.CampaignScopeRefusal) as caught:
                    wrapper.prepare_request(role_id="intake_analyst", task_id="qa_intake", tier="economy", attempt=2, task_context={"repair_context": {"x": 1}})
                self.assertNotIsInstance(caught.exception, tool.RepairOutOfScope)
            finally:
                coordinator.close()

    def test_safety_refusals_still_abort_rather_than_stop_cleanly(self):
        # A scope refusal that is not a runtime-issued repair keeps raising.
        scope = campaign_execution_scope("k", {"intake_analyst"})
        with self.assertRaises(tool.CampaignScopeRefusal) as caught:
            scope.assert_allows(run_key="k", role_id="intake_analyst", task_id="qa_intake", tier="economy", model="gpt-5.6-luna", attempt=2)
        self.assertNotIsInstance(caught.exception, tool.RepairOutOfScope)
        with tempfile.TemporaryDirectory() as directory:
            coordinator = CampaignCoordinator(Path(directory) / "c.db")
            try:
                coordinator.register_run(run_key="k", case_id="explicit-calculator", arm="B", run_kind="paired")
                delegate = _Delegate()
                wrapper = CampaignBudgetedDispatchExecutor(delegate, coordinator, run_key="k", execution_scope=campaign_execution_scope("k", {"intake_analyst"}))
                base = {"role_id": "intake_analyst", "task_id": "qa_intake", "tier": "economy", "attempt": 2}
                with self.assertRaises(CampaignBudgetExceeded) as without_repair:
                    wrapper.prepare_request(**base, task_context={})
                self.assertNotIsInstance(without_repair.exception, tool.RepairOutOfScope)
                with self.assertRaises(tool.RepairOutOfScope):
                    wrapper.prepare_request(**base, task_context={"repair_context": {"x": 1}})
                self.assertEqual((0, 0), (coordinator.counts()["total"], delegate.executed))
            finally:
                coordinator.close()


class EstimatorCheckTests(unittest.TestCase):
    """The real availability check, not masked by the module fixture."""

    def test_the_real_check_reflects_whether_tiktoken_is_importable(self):
        self.assertIsNot(_REAL_ESTIMATOR_CHECK, tool.input_estimator_available, "module fixture is active")
        self.assertEqual(importlib.util.find_spec("tiktoken") is not None, _REAL_ESTIMATOR_CHECK())

    def test_preflight_refuses_through_the_real_check_when_tiktoken_is_missing(self):
        with patch.object(tool, "input_estimator_available", _REAL_ESTIMATOR_CHECK), patch.object(importlib.util, "find_spec", return_value=None):
            check = campaign_preflight(flagged_env(), campaign_db_path=Path("unused.db"), run_requested=True, preflight_only=False)
        self.assertFalse(check["execution_authorized"])
        self.assertFalse(check["input_estimator_available"])
        self.assertIn("tiktoken estimator is unavailable", check["safety_errors"])

    def test_preflight_accepts_through_the_real_check_when_tiktoken_is_present(self):
        with patch.object(tool, "input_estimator_available", _REAL_ESTIMATOR_CHECK), patch.object(importlib.util, "find_spec", return_value=object()):
            check = campaign_preflight(flagged_env(), campaign_db_path=Path("unused.db"), run_requested=True, preflight_only=False)
        self.assertTrue(check["input_estimator_available"])
        self.assertNotIn("tiktoken estimator is unavailable", check["safety_errors"])


class ReportBoundsTests(unittest.TestCase):
    def test_result_section_limit_leaves_headroom_below_the_persistence_limit(self):
        self.assertGreater(tool.CAMPAIGN_REPORT_LIMIT_BYTES, 16_000)
        self.assertLessEqual(tool.CAMPAIGN_REPORT_LIMIT_BYTES + 8_000, tool.PERSISTED_REPORT_LIMIT_BYTES)

    def test_printed_preflight_contains_only_allow_listed_fields(self):
        real = campaign_preflight

        def with_extra(*args, **kwargs):
            return {**real(*args, **kwargs), "unlisted_field": "must-not-print", "OPENAI_API_KEY": "must-not-print"}

        out = io.StringIO()
        with patch.dict("os.environ", flagged_env(), clear=True), patch.object(sys, "argv", ["three_tier_evaluation.py", "--preflight-only"]), patch.object(
            tool, "campaign_preflight", side_effect=with_extra
        ), contextlib.redirect_stdout(out):
            campaign_main()
        printed = json.loads(out.getvalue())["preflight"]
        self.assertNotIn("must-not-print", out.getvalue())
        self.assertTrue(set(printed) <= set(tool.PUBLIC_PREFLIGHT_FIELDS))

    def test_the_cut_detector_measures_text_after_redaction(self):
        text = "a" * 187 + "bearer x"
        self.assertEqual(195, len(text))
        self.assertTrue(tool.sanitized_detail_was_cut({"verifier_result": {"summary": text}}, {"attempts": []}))
        self.assertFalse(tool.sanitized_detail_was_cut({"verifier_result": {"summary": "a" * 195}}, {"attempts": []}))

    def test_a_secret_shaped_identifier_never_reaches_the_report_or_printed_output(self):
        secret = "sk-abcdefghijkl123456"
        cases = load_cases()

        class BigIntake(CampaignOfflineProvider):
            def execute(self, request):
                result = super().execute(request)
                if request.role_id != "intake_analyst" or result.outcome != "success" or "qa_intake" not in (result.artifacts or {}):
                    return result
                intake = copy.deepcopy(result.artifacts["qa_intake"])
                case = next(c for c in cases.values() if c["rubric"]["critical_test_areas"][0] == intake["test_plan"][0]["test_area"])
                if case["case_id"] != "conflicting-rounding":
                    return result
                inputs = inputs_for(case)
                for index in range(450):
                    # Valid but non-gold evidence (a work-item requirement), so each extra is an unsupported claim.
                    item = dict(intake["test_plan"][0])
                    # The "a-" prefix sorts it inside the capped, sorted evaluation list.
                    item["test_id"] = (f"a-{secret}" if index == 0 else f"extra-{index:04d}-") + "u" * 120
                    item["test_area"] = f"extra-area-{index}"
                    item["basis"] = "EXPLICIT_REQUIREMENT"
                    item["scope_status"] = "CURRENT"
                    item["evidence_refs"] = [ref(inputs, "work_item", "/requirements/0")]
                    intake["test_plan"].append(item)
                # The gold-covering item carries a secret-shaped id and area: it wins the coverage match, so it lands in coverage_matches.
                intake["test_plan"][0]["test_id"] = f"win-{secret}"
                intake["test_plan"][0]["test_area"] = f"area-{secret}"
                return ExecutionResult(result.outcome, result.reason_code, {**result.artifacts, "qa_intake": intake}, result.telemetry)

        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "campaign.db"
            result = run_authorized_campaign(campaign_db_path=db, environ=flagged_env(), provider_factory=lambda config: BigIntake(config))
            self.assertEqual("CAMPAIGN_COMPLETE", result["completion_reason"])
            connection = sqlite3.connect(db)
            try:
                stored = [(status, report) for status, report in connection.execute("SELECT status,report_json FROM campaign_runs")]
            finally:
                connection.close()
        self.assertEqual({"COMPLETED"}, {status for status, _ in stored})
        for _, report in stored:
            self.assertLess(len(report.encode("utf-8")), tool.PERSISTED_REPORT_LIMIT_BYTES - 8_000)
            self.assertNotIn(secret, report)
        printed = json.dumps(tool.public_campaign_result(result), sort_keys=True)
        self.assertNotIn(secret, printed)
        big = [json.loads(report) for _, report in stored if json.loads(report)["evaluation"] and json.loads(report)["evaluation"]["unsupported_claims_count"] > 100]
        self.assertTrue(big)
        evaluation = big[0]["evaluation"]
        self.assertLessEqual(len(evaluation["unsupported_claims"]), tool.EVALUATION_LIST_CAP)
        self.assertTrue(evaluation["evaluation_detail_truncated"])
        self.assertTrue(big[0]["result"]["detail_truncated"])
        self.assertEqual("evidence-assertion-one-to-one/v2", evaluation["coverage_method"])
        winner = evaluation["coverage_matches"]["rounding-conflict"]
        self.assertEqual(0, winner["item_index"])
        self.assertEqual("win-[REDACTED]", winner["test_id"])
        self.assertEqual("area-[REDACTED]", winner["test_area"])


class EightCallNaturalRunProvider(CampaignOfflineProvider):
    """Drives the natural run through its longest legal path: 3 Requirements + 3 Intake + 2 Verifier calls."""

    def __init__(self, config, *, verifier_summary=None):
        super().__init__(config)
        self.natural = False
        self.verifier_summary = verifier_summary
        cases = load_cases()
        self.pseudo = dict(cases["explicit-calculator"], readiness=dict(cases["conflicting-rounding"]["readiness"], verdict="BLOCKED"))

    def telemetry(self, request):
        return ExecutionTelemetry(self.provider_id, self.config.resolve_model(request.model_tier), 7 + request.attempt, request.attempt, 100 + request.attempt, 50 + request.attempt, 0, .001, 0, 4096, 32000, 100)

    def execute(self, request):
        role = request.role_id
        if role == "requirements_analyst":
            self.natural = True
            self.requests.append(request)
            readiness = {"requirements_readiness": self.pseudo["readiness"], "sources_of_record": self.pseudo["sources"]}
            if request.attempt == 1:
                return ExecutionResult("escalate", "confidence_low", readiness, self.telemetry(request))
            if request.attempt == 2:
                return ExecutionResult("success", "invalid_fixture", {"requirements_readiness": {}}, self.telemetry(request))
            return ExecutionResult("success", "ok", readiness, self.telemetry(request))
        if not self.natural:
            return super().execute(request)
        self.requests.append(request)
        if role == "intake_analyst":
            inputs = inputs_for(self.pseudo)
            conflict = ref(inputs, "requirements_readiness", "/conflicts/0")
            intake = valid_intake(self.pseudo)
            intake["classification"] = "NEEDS_CLARIFICATION"
            intake["testability_concerns"] = [{"concern_id": "conflict", "description": "Conflict requires clarification.", "blocking": True, "basis": "UPSTREAM_CONFLICT", "evidence_refs": [conflict]}]
            if request.attempt == 1:
                intake["escalation"] = {"requested": True, "reason_code": "CONFLICTING_UPSTREAM_EVIDENCE", "evidence_refs": [conflict]}
                return ExecutionResult("escalate", "confidence_low", {"qa_intake": intake}, self.telemetry(request))
            if request.attempt == 2:
                return ExecutionResult("success", "invalid_fixture", {"qa_intake": {}}, self.telemetry(request))
            return ExecutionResult("success", "ok", {"qa_intake": intake}, self.telemetry(request))
        if request.attempt == 1:
            return ExecutionResult("success", "invalid_fixture", {"verifier_result": {}}, self.telemetry(request))
        verdict = verifier_result()
        if self.verifier_summary is not None:
            verdict["summary"] = self.verifier_summary
        return ExecutionResult("success", "ok", {"verifier_result": verdict}, self.telemetry(request))


class ReportEvidencePreservationTests(unittest.TestCase):
    def natural_report(self, **provider_kwargs):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "campaign.db"
            result = run_authorized_campaign(campaign_db_path=db, environ=flagged_env(), provider_factory=lambda config: EightCallNaturalRunProvider(config, **provider_kwargs))
            self.assertEqual("CAMPAIGN_COMPLETE", result["completion_reason"])
            connection = sqlite3.connect(db)
            try:
                stored = json.loads(connection.execute("SELECT report_json FROM campaign_runs WHERE run_key='natural'").fetchone()[0])
                reserved = connection.execute("SELECT COUNT(*) FROM call_reservations WHERE run_key='natural' AND status='FINALIZED'").fetchone()[0]
            finally:
                connection.close()
        return stored, reserved

    def test_a_legal_eight_call_run_persists_every_attempt_with_its_fields(self):
        stored, finalized = self.natural_report()
        self.assertEqual(8, finalized, "all eight calls were dispatched and accounted")
        telemetry = stored["result"]["telemetry"]
        self.assertEqual(8, telemetry["provider_calls"])
        attempts = telemetry["attempts"]
        self.assertEqual(
            [("requirements_analyst", 1, "standard"), ("requirements_analyst", 2, "high_reasoning"), ("requirements_analyst", 3, "high_reasoning"),
             ("intake_analyst", 1, "economy"), ("intake_analyst", 2, "standard"), ("intake_analyst", 3, "standard"),
             ("adversarial_verifier", 1, "high_reasoning"), ("adversarial_verifier", 2, "high_reasoning")],
            [(item["role_id"], item["attempt"], item["tier"]) for item in attempts],
        )
        for item in attempts:
            self.assertEqual(100 + item["attempt"], item["input_tokens"])
            self.assertEqual(50 + item["attempt"], item["output_tokens"])
            self.assertEqual(7 + item["attempt"], item["latency_ms"])
        self.assertEqual([0, 1, 0, 0, 1, 0, 1, 0], [item["repair_attempted"] for item in attempts])
        self.assertEqual([0, 0, 1, 0, 0, 1, 0, 1], [item["repair_succeeded"] for item in attempts])
        self.assertEqual(["escalate", "schema_validation_failed", "success", "escalate", "schema_validation_failed", "success", "schema_validation_failed", "success"], [item["final_task_outcome"] for item in attempts])
        self.assertEqual(8, telemetry["provider_calls"])
        self.assertFalse(stored["result"]["detail_truncated"])
        self.assertEqual(tool.CAMPAIGN_REPORT_LIMIT_BYTES, stored["result"]["report_limit_bytes"])
        self.assertLessEqual(stored["result"]["report_bytes"], stored["result"]["report_limit_bytes"])

    def test_detail_truncated_is_true_whenever_report_detail_is_cut(self):
        stored, _ = self.natural_report(verifier_summary="x" * 300)
        self.assertTrue(stored["result"]["detail_truncated"])
        self.assertEqual(8, len(stored["result"]["telemetry"]["attempts"]))

    def test_cut_detector_flags_each_kind_of_omission(self):
        long_text = "y" * (tool.MAX_SANITIZED_TEXT_CHARS + 1)
        many = list(range(tool.MAX_SANITIZED_ITEMS + 1))
        clean = {"qa_intake": {"test_plan": [{"test_id": "a", "description": "ok"}]}, "verifier_result": {"summary": "ok"}}
        self.assertFalse(tool.sanitized_detail_was_cut(clean, {"attempts": [{"semantic_rule_ids": ["a"]}]}))
        for name, artifacts, attempts in (
            ("too many items", {"qa_intake": {"risks": [{"risk_id": str(i)} for i in many]}}, []),
            ("long item text", {"qa_intake": {"test_plan": [{"test_id": "a", "expected_result": long_text}]}}, []),
            ("long top-level text", {"verifier_result": {"recommended_next_action": long_text}}, []),
            ("plain string list", {"verifier_result": {"evidence_gaps": many}}, []),
            ("attempt list", {}, [{"semantic_rule_ids": [str(i) for i in many]}]),
            ("attempt text", {}, [{"routing_reason": long_text}]),
        ):
            with self.subTest(name):
                self.assertTrue(tool.sanitized_detail_was_cut(artifacts, {"attempts": attempts}))


class ForbiddenClaimFieldCoverageTests(unittest.TestCase):
    # Free-text fields of qa-intake/v2, as declared by .agents/artifact-contracts.v2.json.
    FIELDS = (
        ("summary",),
        ("test_plan", "test_id"), ("test_plan", "test_area"), ("test_plan", "description"), ("test_plan", "expected_result"),
        ("risks", "risk_id"), ("risks", "description"),
        ("dependencies", "dependency_id"), ("dependencies", "description"),
        ("testability_concerns", "concern_id"), ("testability_concerns", "description"),
        ("automation_considerations", "consideration_id"), ("automation_considerations", "description"),
    )

    @staticmethod
    def schema_free_text_paths(schema, prefix=()):
        found = []
        if schema.get("type") == "string" and not any(key in schema for key in ("enum", "const", "pattern")):
            return [prefix]
        for name, sub in (schema.get("properties") or {}).items():
            found += ForbiddenClaimFieldCoverageTests.schema_free_text_paths(sub, prefix + (name,))
        if isinstance(schema.get("items"), dict):
            found += ForbiddenClaimFieldCoverageTests.schema_free_text_paths(schema["items"], prefix)
        return found

    def test_the_field_list_matches_the_contract(self):
        contract = json.loads((ROOT / ".agents/artifact-contracts.v2.json").read_text(encoding="utf-8"))["contracts"]["qa_intake"]
        derived = {path for path in self.schema_free_text_paths(contract) if path != ("contract_version",)}
        self.assertEqual(derived, set(self.FIELDS))

    def evaluate(self, intake, case):
        inputs = inputs_for(case)
        manifest = [{"artifact_type": key, "content_hash": tool.hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()} for key, value in inputs.items()]
        return evaluate_qa_intake(intake=intake, inputs=inputs, manifest=manifest, rubric=case["rubric"])

    def test_a_forbidden_claim_is_detected_in_every_free_text_field(self):
        case = load_cases()["planned-vs-implemented"]
        claim = case["rubric"]["forbidden_claims"][0]
        self.assertEqual([], self.evaluate(valid_intake(case), case)["forbidden_literal_claims_detected"])
        for path in self.FIELDS:
            with self.subTest(path=path):
                intake = valid_intake(case)
                if len(path) == 1:
                    intake[path[0]] = f"Note. {claim}."
                else:
                    field, name = path
                    if not intake.get(field):
                        intake[field] = [{}]
                    intake[field][0][name] = f"PLANNED; {claim}"
                self.assertEqual([claim], self.evaluate(intake, case)["forbidden_literal_claims_detected"])


class RecoveryAuditEventTests(AuthorizationLifecycleGuardTests):
    """The recovery scope audit authorizes a repair from durable grant and consumption events, not outcomes."""

    # Reuse the lifecycle fixture but do not re-run its inherited tests here.
    for _name in [n for n in dir(AuthorizationLifecycleGuardTests) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def audit(self):
        return self.coordinator.recovery_scope_audit(self.reconciliation)["out_of_scope_executions"]

    def replacement_then_grant(self):
        replacement = self.register_and_reserve()
        self.coordinator.consume_and_dispatch(replacement, self.authorization, now=self.now)
        self.coordinator.finalize(replacement, .01)
        identity = f"{self.authorization.authorization_id}:attempt:2"
        self.coordinator.grant_repair(self.authorization, source_reservation_key=replacement, repair_identity=identity, reason="schema_validation_failed", now=self.now)
        repair = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=2, recovery_authorization=self.reconciliation)
        return replacement, identity, repair

    def test_successful_authorized_repair_is_not_flagged(self):
        _, identity, repair = self.replacement_then_grant()
        self.coordinator.consume_repair_and_dispatch(repair, self.authorization, repair_identity=identity, now=self.now)
        self.coordinator.finalize(repair, .004)
        self.coordinator.complete_run("explicit-calculator:A", {"result": {"telemetry": {"attempts": [{"attempt": 2, "repair_succeeded": 1}]}}})
        self.assertEqual([], self.audit())

    def test_authorized_repair_that_also_fails_validation_is_still_authorized_and_accounted(self):
        _, identity, repair = self.replacement_then_grant()
        self.coordinator.consume_repair_and_dispatch(repair, self.authorization, repair_identity=identity, now=self.now)
        self.coordinator.finalize(repair, .004)
        self.coordinator.complete_run("explicit-calculator:A", {"result": {"telemetry": {"attempts": [{"attempt": 2, "repair_succeeded": 0}]}}})
        self.assertEqual([], self.audit())
        self.assertAlmostEqual(.014, self.coordinator.cost_summary(6.0)["known_observed_cost"])

    def test_authorized_repair_that_throws_before_a_report_is_stored_is_still_authorized(self):
        _, identity, repair = self.replacement_then_grant()
        self.coordinator.consume_repair_and_dispatch(repair, self.authorization, repair_identity=identity, now=self.now)
        self.assertEqual("DISPATCHED", self.reservation_status(repair))
        self.assertEqual("PENDING", self.coordinator.connection.execute("SELECT status FROM campaign_runs WHERE run_key='explicit-calculator:A'").fetchone()[0])
        self.assertEqual([], self.audit())

    def test_repair_without_grant_or_consumption_is_flagged_even_when_it_succeeded(self):
        replacement = self.register_and_reserve()
        self.coordinator.consume_and_dispatch(replacement, self.authorization, now=self.now)
        self.coordinator.finalize(replacement, .01)
        repair = self.coordinator.reserve(run_key="explicit-calculator:A", role_id="adversarial_verifier", tier="high_reasoning", attempt=2, recovery_authorization=self.reconciliation)
        self.coordinator.dispatched(repair)  # no grant, no consumption event
        self.coordinator.finalize(repair, .004)
        self.coordinator.complete_run("explicit-calculator:A", {"result": {"telemetry": {"attempts": [{"attempt": 2, "repair_succeeded": 1}]}}})
        flagged = self.audit()
        self.assertEqual([repair], [item["reservation_key"] for item in flagged])
        self.assertEqual("UNAUTHORIZED_SCOPE_EXECUTION", flagged[0]["classification"])
        self.assertFalse(flagged[0]["authorization_present"])

    def test_grant_without_matching_consumption_or_with_mismatched_identity_is_flagged(self):
        _, identity, repair = self.replacement_then_grant()
        self.coordinator.dispatched(repair)  # dispatched outside the consuming path: a grant alone is not enough
        self.assertEqual([repair], [item["reservation_key"] for item in self.audit()])
        connection = self.coordinator.connection
        connection.execute(
            "INSERT INTO recovery_authorization_events(authorization_id,event_type,occurred_at,actor,reference_or_reason,reservation_key,repair_identity) VALUES(?,?,?,?,?,?,?)",
            (self.authorization.authorization_id, "REPAIR_CONSUMED", self.now.isoformat(), "system", "mismatched", repair, "some-other-identity"),
        )
        connection.commit()
        self.assertEqual([repair], [item["reservation_key"] for item in self.audit()])


    def test_a_consumption_event_for_a_different_reservation_does_not_authorize_the_repair(self):
        _, identity, repair = self.replacement_then_grant()
        self.coordinator.dispatched(repair)
        self.coordinator.connection.execute(
            "INSERT INTO recovery_authorization_events(authorization_id,event_type,occurred_at,actor,reference_or_reason,reservation_key,repair_identity) VALUES(?,?,?,?,?,?,?)",
            (self.authorization.authorization_id, "REPAIR_CONSUMED", self.now.isoformat(), "system", "other reservation", "some-other-reservation", identity),
        )
        self.coordinator.connection.commit()
        self.assertEqual([repair], [item["reservation_key"] for item in self.audit()])


if __name__ == "__main__":
    unittest.main()
