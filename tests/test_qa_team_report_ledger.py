"""Shape tests for the QA Agent Team stage-ledger schema (issue #57).

These prove the schema's structure only. The cross-field honesty rules are the
offline checker's job (issue #58).
"""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from tools.validate_contracts import load_yaml

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / ".agents/schemas/qa-team-report-ledger.v1.schema.json"
EXAMPLE_PATH = ROOT / "tests/fixtures/qa_team_report_ledger.example.v1.json"
WORKFLOW_PATH = ROOT / ".agents/workflows/qa.workflow.json"
LABEL = "agent-reported, not independently verified"


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class LedgerSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = _load(SCHEMA_PATH)
        cls.example = _load(EXAMPLE_PATH)
        cls.validator = Draft202012Validator(cls.schema, format_checker=FormatChecker())

    def errors(self, doc):
        return list(self.validator.iter_errors(doc))

    def mutated(self, fn):
        doc = copy.deepcopy(self.example)
        fn(doc)
        return doc

    def assertRejected(self, doc):
        self.assertTrue(self.errors(doc), "schema accepted an invalid ledger")

    def test_example_is_valid(self):
        Draft202012Validator.check_schema(self.schema)
        self.assertEqual([], [e.message for e in self.errors(self.example)])

    def test_schema_is_registered(self):
        registry = load_yaml(ROOT / ".agents/agent-registry.yaml")
        self.assertEqual(
            ".agents/schemas/qa-team-report-ledger.v1.schema.json",
            registry["schemas"].get("qa_team_report_ledger"),
        )

    def test_stage_keys_match_workflow_nodes(self):
        workflow = _load(WORKFLOW_PATH)
        task_and_gate = {n["id"] for n in workflow["nodes"] if n["type"] in ("task", "gate")}
        self.assertTrue(task_and_gate)
        self.assertEqual(task_and_gate, set(self.schema["properties"]["stages"]["required"]))
        self.assertEqual(task_and_gate, set(self.example["stages"]))

    def test_rejects_missing_claims_label(self):
        self.assertRejected(self.mutated(lambda d: d.pop("claims_label")))

    def test_rejects_wrong_claims_label(self):
        self.assertRejected(self.mutated(lambda d: d.update(claims_label="verified")))

    def test_rejects_unknown_disposition(self):
        self.assertRejected(self.mutated(lambda d: d["stages"]["verify"].update(disposition="DONE")))

    def test_rejects_stage_without_disposition(self):
        self.assertRejected(self.mutated(lambda d: d["stages"]["execute"].pop("disposition")))

    def test_rejects_missing_stage(self):
        self.assertRejected(self.mutated(lambda d: d["stages"].pop("verify")))

    def test_rejects_skipped_or_blocked_without_reason(self):
        for stage in ("triage", "qa_signoff"):
            with self.subTest(stage=stage):
                self.assertRejected(self.mutated(lambda d, s=stage: d["stages"][s].pop("reason")))

    def test_rejects_ran_stage_without_role_model_agent_kind(self):
        for field in ("role", "model", "agent_id", "execution_kind"):
            with self.subTest(field=field):
                self.assertRejected(self.mutated(lambda d, f=field: d["stages"]["execute"].pop(f)))

    def test_rejects_missing_target_revisions(self):
        for field in ("base_revision", "head_revision", "repository"):
            with self.subTest(field=field):
                self.assertRejected(self.mutated(lambda d, f=field: d["target"].pop(f)))
        self.assertRejected(self.mutated(lambda d: d.pop("target")))

    def test_rejects_unknown_execution_kind(self):
        self.assertRejected(self.mutated(lambda d: d["stages"]["execute"].update(execution_kind="simulated")))
        self.assertRejected(self.mutated(lambda d: d["checks"][0].update(execution_kind="simulated")))

    def test_accepts_single_agent_review_without_stages(self):
        def single(d):
            d["report_kind"] = "single_agent_review"
            d.pop("stages")
            d.pop("distinct_verifier_claimed")
        self.assertEqual([], self.errors(self.mutated(single)))

    def test_rejects_team_report_without_stages(self):
        self.assertRejected(self.mutated(lambda d: d.pop("stages")))

    def test_single_agent_review_still_requires_label(self):
        def single(d):
            d["report_kind"] = "single_agent_review"
            d.pop("stages")
            d.pop("claims_label")
        self.assertRejected(self.mutated(single))


if __name__ == "__main__":
    unittest.main()
