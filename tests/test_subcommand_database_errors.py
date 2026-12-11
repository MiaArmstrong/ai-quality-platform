"""Issue #52: every main() subcommand reports sqlite3.Error / CampaignBudgetExceeded as a classified, traceback-free exit."""

from __future__ import annotations

import contextlib
import io
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from tools import three_tier_evaluation as tool

SECRET_PATH_MARKER = "secret-dir-marker"
SECRET_VALUE = "sk-synthetic-value-123"
EXCLUDED = {"run", "run_recovery"}  # covered by ClassifiedDatabaseErrorTests in test_reservation_retry.py


def parser_modes() -> list[str]:
    parser = tool.build_parser()
    group = parser._mutually_exclusive_groups[0]
    return [action.dest for action in group._group_actions if action.dest not in EXCLUDED]


EXTRA_ARGS = {
    "apply_recovery_migration": ["--migration-approval-reference", "ref", "--human-actor", "actor"],
    "apply_recovery_limits_migration": ["--migration-approval-reference", "ref", "--human-actor", "actor"],
    "apply_recovery_authorization_migration": ["--migration-approval-reference", "ref", "--human-actor", "actor"],
    "apply_gate_disposition_migration": ["--migration-approval-reference", "ref", "--human-actor", "actor"],
    "gate_disposition_binding": ["--campaign-run-key", "key"],
    "revoke_recovery_authorization": ["--authorization-id", "a", "--human-actor", "actor", "--revocation-timestamp", "2026-01-01T00:00:00+00:00", "--revocation-reference", "r"],
}
NEEDS_DB = {m for m in parser_modes() if m not in {"preflight_only", "recovery_binding_dry_run"}}

# Where each mode first touches state: a function target, or the CampaignCoordinator constructor / one of its methods.
FUNCTION_TARGETS = {
    "preflight_only": "campaign_preflight",
    "recovery_binding_dry_run": "recovery_binding_preview",
    "recovery_migration_dry_run": "recovery_migration_plan",
    "apply_recovery_migration": "apply_recovery_migration",
    "recovery_limits_migration_dry_run": "recovery_limits_migration_plan",
    "apply_recovery_limits_migration": "apply_recovery_limits_migration",
    "recovery_authorization_migration_dry_run": "recovery_authorization_migration_plan",
    "apply_recovery_authorization_migration": "apply_recovery_authorization_migration",
    "gate_disposition_migration_dry_run": "gate_disposition_migration_plan",
    "apply_gate_disposition_migration": "apply_gate_disposition_migration",
}
COORDINATOR_METHODS = {
    "gate_disposition_binding": "gate_disposition_binding",
    "record_gate_disposition": "record_gate_disposition",
    "revoke_recovery_authorization": "revoke_execution_authorization",
    "record_reconciliation": "record_reconciliation",
}
HINT_STATE_WRITE = "this command makes no provider call"
HINT_DISPATCH = "unresolved dispatched attempt"


def injection_points(mode: str):
    """Yield (label, patch-spec builder) pairs that make the mode raise `error` where it first touches state."""
    if mode in FUNCTION_TARGETS:
        yield "function", lambda error: {FUNCTION_TARGETS[mode]: {"side_effect": error}}
    if mode in COORDINATOR_METHODS:
        yield "constructor", lambda error: {"CampaignCoordinator": {"side_effect": error}}
        def method(error):
            coordinator = MagicMock()
            getattr(coordinator, COORDINATOR_METHODS[mode]).side_effect = error
            coordinator.effective_gate_state.side_effect = error
            return {"CampaignCoordinator": {"return_value": coordinator}}
        yield "method", method


class SubcommandDatabaseErrorTests(unittest.TestCase):
    def invoke(self, mode, specs):
        argv = ["three_tier_evaluation.py", "--" + mode.replace("_", "-"), *EXTRA_ARGS.get(mode, [])]
        with tempfile.TemporaryDirectory(prefix=SECRET_PATH_MARKER) as directory:
            if mode in NEEDS_DB:
                argv += ["--campaign-db", str(Path(directory) / "c.db")]
            out, err = io.StringIO(), io.StringIO()
            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(sys, "argv", argv))
                stack.enter_context(contextlib.redirect_stdout(out))
                stack.enter_context(contextlib.redirect_stderr(err))
                for target, value in specs.items():
                    stack.enter_context(patch.object(tool, target, **value))
                stack.enter_context(patch.object(tool.CampaignGateDisposition, "from_environment", return_value=object()))
                stack.enter_context(patch.object(tool.RecoveryAuthorization, "from_environment", return_value=object()))
                with self.assertRaises(SystemExit) as caught:
                    tool.main()
        code = caught.exception.code
        self.assertNotEqual(0, code)
        message = str(code)
        self.assertNotIn("Traceback", message + out.getvalue() + err.getvalue())
        self.assertNotIn(SECRET_PATH_MARKER, message)
        self.assertNotIn(SECRET_VALUE, message)
        return message

    def each_point(self, error_factory):
        modes = parser_modes()
        for mode in modes:
            for label, build in injection_points(mode):
                with self.subTest(mode=mode, point=label):
                    yield mode, self.invoke(mode, build(error_factory()))

    def test_mode_coverage_is_derived_from_the_parser(self):
        covered = set(FUNCTION_TARGETS) | set(COORDINATOR_METHODS)
        self.assertEqual(set(parser_modes()), covered)
        self.assertTrue(parser_modes())

    def test_locked_and_busy_are_environment(self):
        seen = 0
        for _mode, message in self.each_point(lambda: sqlite3.OperationalError("database is locked")):
            seen += 1
            self.assertIn("OperationalError", message)
            self.assertIn("ENVIRONMENT", message)
        self.assertGreater(seen, 0)

    def test_other_operational_error_is_unknown_and_never_leaks_values_or_paths(self):
        seen = 0
        for _mode, message in self.each_point(lambda: sqlite3.OperationalError(f"unable to open database file {SECRET_PATH_MARKER}/{SECRET_VALUE}")):
            seen += 1
            self.assertIn("UNKNOWN", message)
            self.assertNotIn("ENVIRONMENT", message)
        self.assertGreater(seen, 0)

    def test_constraint_text_is_not_echoed(self):
        seen = 0
        for _mode, message in self.each_point(lambda: sqlite3.IntegrityError(f"UNIQUE constraint failed: call_reservations.reservation_key {SECRET_VALUE}")):
            seen += 1
            self.assertIn("IntegrityError", message)
            self.assertNotIn("call_reservations", message)
        self.assertGreater(seen, 0)

    def test_author_written_trigger_message_passes_through(self):
        seen = 0
        for _mode, message in self.each_point(lambda: sqlite3.IntegrityError("campaign reconciliation is append-only")):
            seen += 1
            self.assertIn("campaign reconciliation is append-only", message)
            self.assertIn("UNKNOWN", message)
        self.assertGreater(seen, 0)

    def test_campaign_budget_exceeded_is_reported_like_run(self):
        seen = 0
        for _mode, message in self.each_point(lambda: tool.CampaignBudgetExceeded("synthetic refusal text")):
            seen += 1
            self.assertEqual("synthetic refusal text", message)
        self.assertGreater(seen, 0)

    def test_hint_matches_what_the_command_does(self):
        for mode, message in self.each_point(lambda: sqlite3.OperationalError("database is locked")):
            with self.subTest(mode=mode):
                self.assertNotIn(HINT_DISPATCH, message)  # no subcommand other than --run/--run-recovery dispatches a provider call
                if mode.startswith("apply_") or mode in {"record_gate_disposition", "revoke_recovery_authorization", "record_reconciliation", "gate_disposition_binding"}:
                    self.assertIn(HINT_STATE_WRITE, message)
                    self.assertIn("--preflight-only", message)
                else:
                    self.assertNotIn("--preflight-only", message)
                    self.assertNotIn(HINT_STATE_WRITE, message)


class RealSqliteThroughMainTests(unittest.TestCase):
    """No mocks: real locked and corrupt database files driven through main() argv."""

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["three_tier_evaluation.py", *argv]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                tool.main()
        self.assertNotEqual(0, caught.exception.code)
        message = str(caught.exception.code)
        self.assertNotIn("Traceback", message + out.getvalue() + err.getvalue())
        return message

    def locked_database(self, directory):
        path = Path(directory) / "locked-campaign.db"
        setup = sqlite3.connect(path)
        try:
            setup.execute("CREATE TABLE t (x)")
            setup.commit()
        finally:
            setup.close()
        holder = sqlite3.connect(path, isolation_level=None)
        holder.execute("BEGIN EXCLUSIVE")
        return path, holder

    def test_locked_database_for_an_apply_migration_and_a_dry_run(self):
        approval = ["--migration-approval-reference", "ref", "--human-actor", "actor"]
        cases = (
            ("--apply-recovery-migration", approval, tool.STATE_WRITE_NOTE),
            ("--recovery-migration-dry-run", [], None),
        )
        with tempfile.TemporaryDirectory(prefix=SECRET_PATH_MARKER) as directory:
            path, holder = self.locked_database(directory)
            try:
                for flag, extra, note in cases:
                    with self.subTest(flag=flag):
                        message = self.run_main([flag, *extra, "--campaign-db", str(path)])
                        self.assertIn("OperationalError; classification ENVIRONMENT", message)
                        self.assertNotIn(SECRET_PATH_MARKER, message)
                        self.assertNotIn("locked-campaign", message)
                        if note:
                            self.assertIn(note, message)
                        else:
                            self.assertNotIn("--preflight-only", message)
            finally:
                holder.close()

    def test_corrupt_database_file_is_unknown(self):
        with tempfile.TemporaryDirectory(prefix=SECRET_PATH_MARKER) as directory:
            path = Path(directory) / "corrupt-campaign.db"
            path.write_bytes(bytes(range(256)) * 64)
            message = self.run_main(["--recovery-migration-dry-run", "--campaign-db", str(path)])
        self.assertIn("DatabaseError; classification UNKNOWN", message)
        self.assertNotIn(SECRET_PATH_MARKER, message)
        self.assertNotIn("corrupt-campaign", message)


if __name__ == "__main__":
    unittest.main()
