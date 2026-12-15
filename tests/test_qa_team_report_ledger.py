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
COMPLETE_EXAMPLE_PATH = ROOT / "tests/fixtures/qa_team_report_ledger.complete.example.v1.json"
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

    HUMAN_SIGNOFF = {"disposition": "RAN", "execution_kind": "human_gate", "human_actor": "qa-owner", "signoff_outcome": "approved"}

    def test_accepts_human_gate_signoff(self):
        for outcome in ("approved", "rejected"):
            with self.subTest(outcome=outcome):
                doc = self.mutated(lambda d, o=outcome: d["stages"].update(qa_signoff={**self.HUMAN_SIGNOFF, "signoff_outcome": o}))
                self.assertEqual([], [e.message for e in self.errors(doc)])

    def test_rejects_human_gate_on_other_stages(self):
        stages = [k for k in self.example["stages"] if k != "qa_signoff"]
        self.assertTrue(stages)
        for stage in stages:
            with self.subTest(stage=stage):
                self.assertRejected(self.mutated(lambda d, s=stage: d["stages"].update({s: dict(self.HUMAN_SIGNOFF)})))

    def test_rejects_human_gate_without_outcome_or_actor(self):
        for field in ("signoff_outcome", "human_actor"):
            with self.subTest(field=field):
                signoff = {k: v for k, v in self.HUMAN_SIGNOFF.items() if k != field}
                self.assertRejected(self.mutated(lambda d, so=signoff: d["stages"].update(qa_signoff=so)))

    def test_human_gate_kind_rejected_on_other_stages_even_when_skipped(self):
        stages = [k for k in self.example["stages"] if k != "qa_signoff"]
        self.assertTrue(stages)
        for stage in stages:
            with self.subTest(stage=stage):
                skipped = {"disposition": "SKIPPED", "reason": "n/a", "execution_kind": "human_gate"}
                self.assertRejected(self.mutated(lambda d, s=stage: d["stages"].update({s: skipped})))

    def test_human_fields_rejected_on_agent_stages(self):
        for field, value in (("human_actor", "someone"), ("signoff_outcome", "approved")):
            with self.subTest(field=field):
                self.assertRejected(self.mutated(lambda d, f=field, v=value: d["stages"]["execute"].update({f: v})))

    def test_complete_example_is_valid_and_consistent(self):
        complete = _load(COMPLETE_EXAMPLE_PATH)
        self.assertEqual([], [e.message for e in self.validator.iter_errors(complete)])
        self.assertTrue(complete["completion_claimed"])
        self.assertEqual("human_gate", complete["stages"]["qa_signoff"]["execution_kind"])
        self.assertEqual("RAN", complete["stages"]["knowledge_closeout"]["disposition"])
        self.assertNotEqual(complete["stages"]["execute"]["agent_id"], complete["stages"]["verify"]["agent_id"])
        self.assertTrue(complete["checks"])
        for check in complete["checks"]:
            self.assertEqual(complete["target"]["repository"], check["ran_in"]["repository"])
            self.assertEqual(complete["target"]["head_revision"], check["ran_in"]["revision"])

    def test_rejects_agent_signoff_carrying_human_fields(self):
        agent = {"disposition": "RAN", "execution_kind": "native_delegation", "role": "orchestrator", "model": "m", "agent_id": "a"}
        self.assertRejected(self.mutated(lambda d: d["stages"].update(qa_signoff={**agent, "signoff_outcome": "approved", "human_actor": "qa-owner"})))
        self.assertRejected(self.mutated(lambda d: d["stages"].update(qa_signoff={**agent, "signoff_outcome": "approved"})))
        self.assertRejected(self.mutated(lambda d: d["stages"].update(qa_signoff={**agent, "human_actor": "qa-owner"})))

    def test_rejects_human_gate_with_model_or_agent_id(self):
        for field in ("model", "agent_id"):
            with self.subTest(field=field):
                signoff = {**self.HUMAN_SIGNOFF, field: "x"}
                self.assertRejected(self.mutated(lambda d, so=signoff: d["stages"].update(qa_signoff=so)))

    def test_human_gate_role_is_optional(self):
        signoff = {**self.HUMAN_SIGNOFF, "role": "human_qa_engineer"}
        self.assertEqual([], self.errors(self.mutated(lambda d: d["stages"].update(qa_signoff=signoff))))

    def test_rejects_signoff_outcome_on_skipped_or_blocked(self):
        for disposition in ("SKIPPED", "BLOCKED"):
            with self.subTest(disposition=disposition):
                signoff = {"disposition": disposition, "reason": "r", "signoff_outcome": "approved"}
                self.assertRejected(self.mutated(lambda d, so=signoff: d["stages"].update(qa_signoff=so)))

    def test_rejects_signoff_outcome_on_skipped_human_gate(self):
        for disposition in ("SKIPPED", "BLOCKED"):
            with self.subTest(disposition=disposition):
                signoff = {"disposition": disposition, "reason": "r", "execution_kind": "human_gate", "signoff_outcome": "approved"}
                self.assertRejected(self.mutated(lambda d, so=signoff: d["stages"].update(qa_signoff=so)))

    def test_rejects_human_fields_without_human_gate_kind(self):
        signoff = {"disposition": "SKIPPED", "reason": "r", "human_actor": "qa-owner"}
        self.assertRejected(self.mutated(lambda d: d["stages"].update(qa_signoff=signoff)))

    def test_rejects_human_gate_check(self):
        self.assertTrue(self.example["checks"])
        self.assertRejected(self.mutated(lambda d: d["checks"][0].update(execution_kind="human_gate")))

    def test_rejects_unknown_signoff_outcome(self):
        self.assertRejected(self.mutated(lambda d: d["stages"].update(qa_signoff={**self.HUMAN_SIGNOFF, "signoff_outcome": "maybe"})))

    def test_agent_signoff_still_needs_model_and_agent(self):
        signoff = {"disposition": "RAN", "execution_kind": "native_delegation", "role": "orchestrator"}
        self.assertRejected(self.mutated(lambda d: d["stages"].update(qa_signoff=signoff)))

    def test_ran_in_accepted_and_validated(self):
        self.assertTrue(self.example["checks"])
        self.assertIn("ran_in", self.example["checks"][0])
        self.assertRejected(self.mutated(lambda d: d["checks"][0]["ran_in"].update(revision="NOTHEX1")))
        self.assertRejected(self.mutated(lambda d: d["checks"][0]["ran_in"].pop("repository")))
        self.assertRejected(self.mutated(lambda d: d["checks"][0]["ran_in"].update(extra="x")))

    def test_check_result_is_optional_and_enumerated(self):
        self.assertTrue(self.example["checks"])
        self.assertNotIn("result", self.example["checks"][0])
        self.assertEqual([], self.errors(self.example))
        for good in ("pass", "fail", "error"):
            with self.subTest(result=good):
                self.assertEqual([], self.errors(self.mutated(lambda d, g=good: d["checks"][0].update(result=g))))
        for bad in ("passed", "FAIL", "", None, True):
            with self.subTest(result=bad):
                self.assertRejected(self.mutated(lambda d, b=bad: d["checks"][0].update(result=b)))

    def test_rejects_malformed_revision(self):
        for bad in ("ABCDEF1", "abcdef", "12345", "abc1234\n", "abc123g", ""):
            with self.subTest(revision=bad):
                self.assertRejected(self.mutated(lambda d, b=bad: d["target"].update(head_revision=b)))
                self.assertRejected(self.mutated(lambda d, b=bad: d["checks"][0]["ran_in"].update(revision=b)))

    def test_rejects_unknown_stage_field(self):
        self.assertRejected(self.mutated(lambda d: d["stages"]["execute"].update(surprise=True)))

    def test_rejects_whitespace_only_text(self):
        self.assertRejected(self.mutated(lambda d: d["stages"]["execute"].update(role="  ")))
        self.assertRejected(self.mutated(lambda d: d["stages"]["triage"].update(reason="\n")))
        self.assertRejected(self.mutated(lambda d: d["target"].update(repository=" ")))
        self.assertRejected(self.mutated(lambda d: d["checks"][0].update(output_location="\t")))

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
