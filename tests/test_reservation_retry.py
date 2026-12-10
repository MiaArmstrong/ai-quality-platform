"""Issue #38: a crash before dispatch must be retryable without an IntegrityError.

Offline and synthetic only: temporary SQLite campaign databases, no provider and no API key.  Every
assertion reads the authoritative state (call_reservations) back from the database.
"""

import contextlib
import io
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_three_tier_evaluation import recovery_authorization
from tools import three_tier_evaluation as tool
from tools.three_tier_evaluation import (
    CampaignBudgetedDispatchExecutor,
    CampaignBudgetExceeded,
    CampaignCoordinator,
    campaign_execution_scope,
    classified_database_error,
    main as campaign_main,
    recovery_binding_preview,
)

VERIFIER = dict(role_id="adversarial_verifier", tier="high_reasoning")
BASE = "a:adversarial_verifier:1"


class _Delegate:
    authorization = None

    def __init__(self, fail_prepare=False):
        self.fail_prepare = fail_prepare

    def attempt_descriptor(self, role_id, tier):
        return {"provider": "offline", "model": "gpt-5.6-sol"}

    def prepare_request(self, **kwargs):
        if self.fail_prepare:
            raise RuntimeError("synthetic prepare failure")
        return {}

    def execute(self, **kwargs):
        raise AssertionError("must not dispatch")


class _LockProbe:
    """Connection proxy that, at the first statement matching `marker`, probes whether another writer is locked out."""

    def __init__(self, real, db, marker):
        self._real, self._db, self._marker, self.locked = real, db, marker, None

    def __getattr__(self, name):
        return getattr(self._real, name)

    def execute(self, sql, *args):
        if self.locked is None and sql.startswith(self._marker):
            other = sqlite3.connect(self._db, timeout=0)
            try:
                other.execute("BEGIN IMMEDIATE")
                self.locked = False
                other.rollback()
            except sqlite3.OperationalError as exc:
                self.locked = "locked" in str(exc)
            finally:
                other.close()
        return self._real.execute(sql, *args)


class _Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "campaign.db"
        self.coordinator = self.open()
        self.register_runs()

    def register_runs(self):
        self.coordinator.register_run(run_key="a", case_id="explicit-calculator", arm="A", run_kind="paired")

    def open(self):
        coordinator = CampaignCoordinator(self.db)
        self.addCleanup(coordinator.close)
        return coordinator

    def rows(self, where="1=1"):
        connection = sqlite3.connect(self.db)
        try:
            return connection.execute(f"SELECT reservation_key,status,attempt,run_key,role_id,tier FROM call_reservations WHERE {where} ORDER BY rowid").fetchall()
        finally:
            connection.close()

    def crash_and_restart(self):
        """Restart after a crash that left RESERVED rows: a fresh coordinator resumes the run."""
        restarted = self.open()
        self.assertEqual(("RETRYABLE", None), restarted.resume_or_register(run_key="a", case_id="explicit-calculator", arm="A", run_kind="paired"))
        return restarted


class RetryAfterRolledBackReservationTests(_Base):
    def test_retry_after_crash_before_dispatch_reserves_a_new_key(self):
        wrapper = CampaignBudgetedDispatchExecutor(_Delegate(), self.coordinator, run_key="a", execution_scope=campaign_execution_scope("a", {"adversarial_verifier"}))
        wrapper.prepare_request(task_id="adversarial_verify", attempt=1, **VERIFIER)  # then the process "crashes"
        self.assertEqual([(BASE, "RESERVED")], [row[:2] for row in self.rows()])
        restarted = self.crash_and_restart()
        retry = CampaignBudgetedDispatchExecutor(_Delegate(), restarted, run_key="a", execution_scope=campaign_execution_scope("a", {"adversarial_verifier"}))
        retry.prepare_request(task_id="adversarial_verify", attempt=1, **VERIFIER)
        self.assertEqual([(BASE, "ROLLED_BACK", 1), (f"{BASE}:retry:1", "RESERVED", 1)], [row[:3] for row in self.rows()])

    def test_retry_dispatch_and_finalize_count_exactly_one_call_and_cost(self):
        self.coordinator.reserve(run_key="a", **VERIFIER, attempt=1)
        restarted = self.crash_and_restart()
        key = restarted.reserve(run_key="a", **VERIFIER, attempt=1)
        self.assertEqual(f"{BASE}:retry:1", key)
        restarted.dispatched(key)
        restarted.finalize(key, .01)
        self.assertEqual([(BASE, "ROLLED_BACK"), (key, "FINALIZED")], [row[:2] for row in self.rows()])
        self.assertEqual(1, restarted.counts()["total"])
        summary = restarted.cost_summary(6.0)
        self.assertEqual(.01, summary["known_observed_cost"])
        self.assertTrue(summary["observed_cost_complete"])

    def test_repeated_crash_cycles_allocate_increasing_keys_and_count_only_the_active_row(self):
        for cycle in range(1, 5):
            self.open().reserve(run_key="a", **VERIFIER, attempt=1)
            restarted = self.crash_and_restart()
            self.assertEqual(cycle, len(self.rows("status='ROLLED_BACK'")))
        key = restarted.reserve(run_key="a", **VERIFIER, attempt=1)
        self.assertEqual(f"{BASE}:retry:4", key)
        self.assertEqual(4, len(self.rows("status='ROLLED_BACK'")))
        self.assertEqual([key], [row[0] for row in self.rows("status='RESERVED'")])
        counts = restarted.counts()
        self.assertEqual((1, {"high_reasoning": 1}, 4), (counts["total"], counts["by_tier"], counts["rolled_back_reservations"]))
        # the run still has its full per-role allowance: attempt 2 fits, a third attempt does not
        restarted.reserve(run_key="a", **VERIFIER, attempt=2)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "per-run or per-role"):
            restarted.reserve(run_key="a", **VERIFIER, attempt=3)

    def test_campaign_wide_and_per_tier_ceilings_ignore_rolled_back_rows_but_count_the_active_one(self):
        connection = sqlite3.connect(self.db)
        for index, (tier, count) in enumerate((("economy", 4), ("standard", 10), ("high_reasoning", 14))):
            for item in range(count):
                connection.execute("INSERT INTO call_reservations VALUES(?,?,?,?,?,?,?)", (f"seed-{tier}-{item}", "seeded-run", "seed-role", tier, 1, "FINALIZED", .001))
        connection.commit()
        connection.close()
        self.coordinator.close()
        for _ in range(3):  # three crash/retry cycles at the final campaign and Sol slot
            self.open().reserve(run_key="a", **VERIFIER, attempt=1)
            restarted = self.crash_and_restart()
        key = restarted.reserve(run_key="a", **VERIFIER, attempt=1)
        self.assertEqual(f"{BASE}:retry:3", key)
        self.assertEqual(3, len(self.rows("status='ROLLED_BACK'")))
        self.assertEqual(29, restarted.counts()["total"])
        self.assertEqual(15, restarted.counts()["by_tier"]["high_reasoning"])
        restarted.register_run(run_key="b", case_id="explicit-calculator", arm="B", run_kind="paired")
        with self.assertRaisesRegex(CampaignBudgetExceeded, "campaign-wide provider call ceiling"):
            restarted.reserve(run_key="b", role_id="intake_analyst", tier="economy", attempt=1)

    def test_retry_row_keeps_the_original_attempt_identity(self):
        self.coordinator.reserve(run_key="a", **VERIFIER, attempt=1)
        key = self.crash_and_restart().reserve(run_key="a", **VERIFIER, attempt=1)
        self.assertEqual([(key, "RESERVED", 1, "a", "adversarial_verifier", "high_reasoning")], self.rows("reservation_key LIKE '%:retry:%'"))

    def test_in_process_prepare_failure_rolls_back_and_the_next_prepare_uses_a_retry_key(self):
        scope = campaign_execution_scope("a", {"adversarial_verifier"})
        failing = CampaignBudgetedDispatchExecutor(_Delegate(fail_prepare=True), self.coordinator, run_key="a", execution_scope=scope)
        with self.assertRaisesRegex(RuntimeError, "synthetic prepare failure"):
            failing.prepare_request(task_id="adversarial_verify", attempt=1, **VERIFIER)
        self.assertEqual([(BASE, "ROLLED_BACK")], [row[:2] for row in self.rows()])
        CampaignBudgetedDispatchExecutor(_Delegate(), self.coordinator, run_key="a", execution_scope=scope).prepare_request(task_id="adversarial_verify", attempt=1, **VERIFIER)
        self.assertEqual([(BASE, "ROLLED_BACK"), (f"{BASE}:retry:1", "RESERVED")], [row[:2] for row in self.rows()])

    def test_rolled_back_count_is_reported_and_zero_without_rollbacks(self):
        self.assertEqual(0, self.coordinator.counts()["rolled_back_reservations"])
        self.coordinator.reserve(run_key="a", **VERIFIER, attempt=1)
        self.coordinator.rollback(BASE)
        counts = self.coordinator.counts()
        self.assertEqual((0, 1), (counts["total"], counts["rolled_back_reservations"]))

    def test_retry_key_probe_is_an_exact_match_not_a_like_pattern(self):
        # '_' is a LIKE wildcard: a similarly shaped but different key must not push the counter forward.
        connection = sqlite3.connect(self.db)
        connection.execute("INSERT INTO call_reservations VALUES(?,?,?,?,?,?,NULL)", (f"{BASE}:retryX1", "a", "adversarial_verifier", "high_reasoning", 1, "ROLLED_BACK"))
        connection.execute("INSERT INTO call_reservations VALUES(?,?,?,?,?,?,NULL)", (BASE, "a", "adversarial_verifier", "high_reasoning", 1, "ROLLED_BACK"))
        connection.commit()
        connection.close()
        self.assertEqual(f"{BASE}:retry:1", self.coordinator.reserve(run_key="a", **VERIFIER, attempt=1))


class AutomaticRetryStillForbiddenTests(_Base):
    def test_dispatched_attempt_blocks_resume_and_creates_no_retry_key(self):
        key = self.coordinator.reserve(run_key="a", **VERIFIER, attempt=1)
        self.coordinator.dispatched(key)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "automatic paid retry is forbidden"):
            self.coordinator.resume_or_register(run_key="a", case_id="explicit-calculator", arm="A", run_kind="paired")
        with self.assertRaisesRegex(CampaignBudgetExceeded, "attempt already reserved or dispatched"):
            self.coordinator.reserve(run_key="a", **VERIFIER, attempt=1)
        self.assertEqual([(key, "DISPATCHED")], [row[:2] for row in self.rows()])

    def test_finalized_attempt_blocks_resume_and_creates_no_retry_key(self):
        key = self.coordinator.reserve(run_key="a", **VERIFIER, attempt=1)
        self.coordinator.dispatched(key)
        self.coordinator.finalize(key, .01)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "finalized paid attempts"):
            self.coordinator.resume_or_register(run_key="a", case_id="explicit-calculator", arm="A", run_kind="paired")
        with self.assertRaisesRegex(CampaignBudgetExceeded, "attempt already reserved or dispatched"):
            self.coordinator.reserve(run_key="a", **VERIFIER, attempt=1)
        self.assertEqual([(key, "FINALIZED")], [row[:2] for row in self.rows()])


class ActiveAttemptGuardAndAtomicityTests(_Base):
    def test_active_reserved_attempt_is_refused_by_a_second_coordinator_and_no_retry_row_appears(self):
        key = self.coordinator.reserve(run_key="a", **VERIFIER, attempt=1)
        other = self.open()
        with self.assertRaisesRegex(CampaignBudgetExceeded, "attempt already reserved or dispatched"):
            other.reserve(run_key="a", **VERIFIER, attempt=1)
        self.assertEqual([(key, "RESERVED")], [row[:2] for row in self.rows()])
        self.assertEqual([], self.rows("reservation_key LIKE '%:retry:%'"))

    def test_reserve_holds_the_write_lock_while_it_checks_and_inserts(self):
        probe = _LockProbe(self.coordinator.connection, self.db, "SELECT COUNT(*) FROM call_reservations")
        self.coordinator.connection = probe
        self.coordinator.reserve(run_key="a", **VERIFIER, attempt=1)
        self.assertIs(True, probe.locked)

    def test_resume_holds_the_write_lock_while_it_reads_and_sweeps(self):
        self.coordinator.reserve(run_key="a", **VERIFIER, attempt=1)
        probe = _LockProbe(self.coordinator.connection, self.db, "SELECT reservation_key,status FROM call_reservations")
        self.coordinator.connection = probe
        self.assertEqual("RETRYABLE", self.coordinator.resume_or_register(run_key="a", case_id="explicit-calculator", arm="A", run_kind="paired")[0])
        self.assertIs(True, probe.locked)
        self.assertFalse(self.coordinator.connection.in_transaction)

    def test_refused_reserve_leaves_no_open_transaction(self):
        with self.assertRaises(CampaignBudgetExceeded):
            self.coordinator.reserve(run_key="a", role_id="intake_analyst", tier="economy", attempt=1)
        self.assertFalse(self.coordinator.connection.in_transaction)
        self.assertEqual([], self.rows())


class RecoveryPathTests(_Base):
    def register_runs(self):
        self.coordinator.register_run(run_key="explicit-calculator:A", case_id="explicit-calculator", arm="A", run_kind="paired")
        self.original = self.coordinator.reserve(run_key="explicit-calculator:A", **VERIFIER, attempt=1)
        self.coordinator.dispatched(self.original)
        self.authorization = recovery_authorization(**recovery_binding_preview())
        self.coordinator.record_reconciliation(self.authorization)
        self.run = "explicit-calculator:A"

    def test_recovery_replacement_still_reserves_beside_the_dispatched_original(self):
        replacement = self.coordinator.reserve(run_key=self.run, **VERIFIER, attempt=1, recovery_authorization=self.authorization)
        self.assertEqual(f"{self.original}:replacement:1", replacement)
        self.assertEqual("DISPATCHED", self.rows(f"reservation_key='{self.original}'")[0][1])
        self.assertEqual("RESERVED", self.rows(f"reservation_key='{replacement}'")[0][1])

    def test_recovery_fails_closed_instead_of_allocating_a_retry_key(self):
        replacement = self.coordinator.reserve(run_key=self.run, **VERIFIER, attempt=1, recovery_authorization=self.authorization)
        self.coordinator.link_replacement(self.authorization, replacement)
        self.coordinator.dispatched(replacement)
        self.coordinator.finalize(replacement, .02)
        repair = self.coordinator.reserve(run_key=self.run, **VERIFIER, attempt=2, recovery_authorization=self.authorization)
        self.assertEqual(f"{self.run}:adversarial_verifier:2", repair)
        self.coordinator.rollback(repair)
        before = self.rows()
        audit_before = self.coordinator.recovery_scope_audit(self.authorization)
        with self.assertRaisesRegex(CampaignBudgetExceeded, "recovery reservation key already exists"):
            self.coordinator.reserve(run_key=self.run, **VERIFIER, attempt=2, recovery_authorization=self.authorization)
        self.assertEqual(before, self.rows())
        self.assertEqual([], self.rows("reservation_key LIKE '%:retry:%'"))
        self.assertEqual(audit_before, self.coordinator.recovery_scope_audit(self.authorization))


class ClassifiedDatabaseErrorTests(unittest.TestCase):
    def run_main(self, argv, **patches):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, patch.object(sys, "argv", ["three_tier_evaluation.py", *argv, "--campaign-db", str(Path(directory) / "c.db")]), contextlib.redirect_stdout(output):
            with contextlib.ExitStack() as stack:
                for target, value in patches.items():
                    stack.enter_context(patch.object(tool, target, **value))
                with self.assertRaises(SystemExit) as caught:
                    campaign_main()
        self.assertNotEqual(0, caught.exception.code)
        return str(caught.exception.code)

    def run_patches(self, error):
        return dict(
            campaign_preflight={"return_value": {}}, public_preflight={"return_value": {}}, paired_plan={"return_value": {}},
            require_campaign_execution={"return_value": None}, run_authorized_campaign={"side_effect": error},
        )

    def test_run_reports_class_and_environment_classification_for_a_locked_database(self):
        message = self.run_main(["--run"], **self.run_patches(sqlite3.OperationalError("database is locked")))
        self.assertIn("OperationalError", message)
        self.assertIn("ENVIRONMENT", message)
        self.assertIn("--preflight-only", message)
        self.assertIn("unresolved dispatched attempt", message)

    def test_run_never_echoes_constraint_text_tables_or_values(self):
        message = self.run_main(["--run"], **self.run_patches(sqlite3.IntegrityError("UNIQUE constraint failed: call_reservations.reservation_key")))
        self.assertIn("IntegrityError", message)
        self.assertIn("UNKNOWN", message)
        self.assertNotIn("call_reservations", message)
        self.assertNotIn("Traceback", message)

    def test_run_recovery_reports_the_same_classified_error(self):
        message = self.run_main(["--run-recovery"], run_authorized_recovery={"side_effect": sqlite3.OperationalError("database is locked")})
        self.assertIn("ENVIRONMENT", message)
        self.assertIn("--preflight-only", message)

    def test_author_written_trigger_messages_pass_through(self):
        message = classified_database_error(sqlite3.IntegrityError("reconciled dispatched reservation is immutable"))
        self.assertIn("reconciled dispatched reservation is immutable", message)
        self.assertIn("UNKNOWN", message)


if __name__ == "__main__":
    unittest.main()
