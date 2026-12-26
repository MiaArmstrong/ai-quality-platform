"""Issue #55: state-requiring subcommands must never create a campaign database at a mistyped --campaign-db path.

Real temporary SQLite, offline, synthetic values only.  Each assertion observes the filesystem (the authoritative state)
as well as the exit message.
"""

from __future__ import annotations

import ast
import contextlib
import sqlite3
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import three_tier_evaluation as tool

MESSAGE = "campaign database not found: --campaign-db must point to an existing campaign database"
SECRET_DIR = "secret-dir-marker"
COMMANDS = {
    "--gate-disposition-binding": ["--campaign-run-key", "nope"],
    "--record-gate-disposition": [],
    "--revoke-recovery-authorization": ["--authorization-id", "a", "--human-actor", "actor", "--revocation-timestamp", "2026-01-01T00:00:00+00:00", "--revocation-reference", "r"],
    "--record-reconciliation": [],
}


class MustExistTests(unittest.TestCase):
    def run_main(self, flag, db):
        argv = ["three_tier_evaluation.py", flag, *COMMANDS[flag], "--campaign-db", str(db)]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(sys, "argv", argv))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            # The env-driven commands need a parsed authorization before they open the database; the open must refuse first.
            stack.enter_context(patch.object(tool.CampaignGateDisposition, "from_environment", return_value=object()))
            stack.enter_context(patch.object(tool.RecoveryAuthorization, "from_environment", return_value=object()))
            with self.assertRaises(SystemExit) as caught:
                tool.main()
        self.assertNotIn("Traceback", out.getvalue() + err.getvalue())
        self.assertNotEqual(0, caught.exception.code)
        return str(caught.exception.code)

    def test_missing_file_is_refused_and_not_created(self):
        for flag in COMMANDS:
            with self.subTest(flag=flag), tempfile.TemporaryDirectory(prefix=SECRET_DIR) as directory:
                db = Path(directory) / "typo.sqlite"
                message = self.run_main(flag, db)
                self.assertEqual(MESSAGE, message)
                self.assertFalse(db.exists(), "no campaign database may be created")
                self.assertEqual([], list(Path(directory).iterdir()))

    def test_missing_parent_directory_is_refused_and_not_created(self):
        for flag in COMMANDS:
            with self.subTest(flag=flag), tempfile.TemporaryDirectory(prefix=SECRET_DIR) as directory:
                parent = Path(directory) / "absent"
                message = self.run_main(flag, parent / "typo.sqlite")
                self.assertEqual(MESSAGE, message)
                self.assertFalse(parent.exists())
                self.assertEqual([], list(Path(directory).iterdir()))

    def test_zero_byte_file_is_refused_and_left_unchanged(self):
        for flag in COMMANDS:
            with self.subTest(flag=flag), tempfile.TemporaryDirectory(prefix=SECRET_DIR) as directory:
                db = Path(directory) / "empty.sqlite"
                db.write_bytes(b"")
                message = self.run_main(flag, db)
                self.assertEqual(MESSAGE, message)
                self.assertTrue(db.exists())
                self.assertEqual(b"", db.read_bytes(), "the empty file must not gain a schema")
                self.assertEqual(["empty.sqlite"], [p.name for p in Path(directory).iterdir()], "no journal or sibling file")

    def test_existing_but_unopenable_path_is_not_reported_as_missing(self):
        # Verifier A1: an existing path SQLite cannot open (a directory here; denied ACLs and UNC paths behave the same)
        for flag in COMMANDS:
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "campaign.sqlite"
                db.mkdir()
                message = self.run_main(flag, db)
                self.assertEqual(tool.CAMPAIGN_DB_UNOPENABLE_MESSAGE, message)
                self.assertNotIn(str(db), message)
                self.assertEqual([], list(db.iterdir()), "nothing may be created inside the directory")
        with tempfile.TemporaryDirectory() as tmp:  # an existing file whose read-write open fails
            db = Path(tmp) / "campaign.sqlite"
            db.write_bytes(b"x")
            with patch.object(tool.sqlite3, "connect", side_effect=sqlite3.OperationalError("unable to open database file")):
                with self.assertRaises(tool.CampaignBudgetExceeded) as caught:
                    tool.CampaignCoordinator(db, must_exist=True)
            self.assertEqual(tool.CAMPAIGN_DB_UNOPENABLE_MESSAGE, str(caught.exception))
            self.assertEqual(b"x", db.read_bytes())

    def test_every_campaign_db_open_in_run_mode_requires_existence(self):
        # Verifier A2: a new subcommand that opens --campaign-db must not silently create it, and COMMANDS must list it
        tree = ast.parse(Path(tool.__file__).read_text(encoding="utf-8"))
        run_mode = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_mode")
        calls = [n for n in ast.walk(run_mode) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "CampaignCoordinator"]
        self.assertTrue(calls, "run_mode must open the campaign database somewhere")
        for call in calls:
            with self.subTest(line=call.lineno):
                must_exist = [k for k in call.keywords if k.arg == "must_exist"]
                self.assertTrue(must_exist and isinstance(must_exist[0].value, ast.Constant) and must_exist[0].value.value is True,
                                f"CampaignCoordinator(...) at line {call.lineno} in run_mode must pass must_exist=True")
        self.assertEqual(len(COMMANDS), len(calls), "every state-requiring command opened in run_mode must be listed in COMMANDS")

    def test_refusal_message_does_not_leak_the_path(self):
        with tempfile.TemporaryDirectory(prefix=SECRET_DIR) as directory:
            self.assertNotIn(SECRET_DIR, self.run_main("--gate-disposition-binding", Path(directory) / "x.sqlite"))

    def test_existing_valid_database_is_still_opened(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "campaign.sqlite"
            tool.CampaignCoordinator(db).close()
            size = db.stat().st_size
            self.assertGreater(size, 0)
            message = self.run_main("--gate-disposition-binding", db)
            self.assertEqual("gate disposition requires a completed immutable campaign snapshot", message)
            self.assertEqual(size, db.stat().st_size)

    def test_constructor_must_exist_semantics(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "campaign.sqlite"
            with self.assertRaises(tool.CampaignBudgetExceeded):
                tool.CampaignCoordinator(db, must_exist=True)
            self.assertFalse(db.exists())
            tool.CampaignCoordinator(db).close()  # default still creates a new database, as --run and --run-recovery rely on
            self.assertGreater(db.stat().st_size, 0)
            tool.CampaignCoordinator(db, must_exist=True).close()

    def test_must_exist_is_keyword_only(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(TypeError):
                tool.CampaignCoordinator(Path(directory) / "c.sqlite", True)


if __name__ == "__main__":
    unittest.main()
