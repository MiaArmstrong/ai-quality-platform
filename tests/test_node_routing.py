from __future__ import annotations

import copy
import tempfile
import unittest
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from orchestration.compiler import CompiledSystem, compile_system
from orchestration.context import ContextCompiler
from orchestration.provider_executor import ProviderRoleExecutor, RoleDispatchExecutor
from orchestration.providers.openai import OpenAIProvider, OpenAIProviderConfig
from orchestration.runtime import MockRoleExecutor, OrchestrationEngine, SQLiteEventStore
from tests.test_provider_adapter import FakeResponses, artifact_payload
from tools.validate_contracts import validate_registry_data


ROOT = Path(__file__).resolve().parents[1]


def with_node_routing(compiled: CompiledSystem, workflow_id: str, node_id: str, routing: dict) -> CompiledSystem:
    data = compiled.as_dict()
    workflow = data["workflows"][workflow_id]
    next(node for node in workflow["nodes"] if node["id"] == node_id)["routing"] = routing
    return CompiledSystem(
        data["schema_version"], data["snapshot_hash"], data["source_hashes"],
        data["registry"], data["workflows"], tuple(data["artifact_types"]),
        data["artifact_contracts"], data["capabilities"],
    )


class NodeRoutingContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compiled = compile_system(ROOT)

    def errors_for(self, routing: dict) -> list[str]:
        registry = copy.deepcopy(self.compiled.as_dict()["registry"])
        workflows = copy.deepcopy(self.compiled.as_dict()["workflows"])
        next(node for node in workflows["automate"]["nodes"] if node["id"] == "implement")["routing"] = routing
        return validate_registry_data(ROOT, registry, workflows)

    def test_accepts_known_upward_node_route(self):
        self.assertEqual([], self.errors_for({"initial_tier": "economy", "escalation_tier": "standard"}))

    def test_rejects_unknown_same_and_downward_routes(self):
        cases = (
            ({"initial_tier": "unknown", "escalation_tier": "standard"}, "unknown initial tier"),
            ({"initial_tier": "economy", "escalation_tier": "unknown"}, "unknown escalation tier"),
            ({"initial_tier": "standard", "escalation_tier": "standard"}, "not allowed"),
            ({"initial_tier": "standard", "escalation_tier": "economy"}, "higher tier"),
        )
        for routing, expected in cases:
            with self.subTest(routing=routing):
                self.assertTrue(any(expected in error for error in self.errors_for(routing)))


class NodeRoutingRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SQLiteEventStore(Path(self.temp.name) / "runtime.db")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_override_controls_initial_escalation_and_routing_telemetry(self):
        compiled = with_node_routing(
            compile_system(ROOT), "automate", "implement",
            {"initial_tier": "economy", "escalation_tier": "standard"},
        )
        executor = MockRoleExecutor({"implement": ["escalate", "success"]})
        engine = OrchestrationEngine(compiled, self.store, executor)
        run_id = engine.start({"id": "ROUTING-1"})
        engine.decide_gate(run_id, "approved", "test-human", "approved")
        engine.resume(run_id)
        rows = self.store.connection.execute(
            "SELECT requested_tier,selected_tier,transition FROM routing_events WHERE run_id=? AND task_id='implement' ORDER BY id",
            (run_id,),
        ).fetchall()
        self.assertEqual(
            [("economy", "economy", "none"), ("economy", "standard", "escalate")],
            [tuple(row) for row in rows],
        )

    def test_effective_escalation_is_unavailable_after_reaching_node_target(self):
        class CapturingExecutor(MockRoleExecutor):
            def __init__(self):
                super().__init__({"implement": ["escalate", "success"]})
                self.availability = []
            def execute(self, **kwargs):
                if kwargs["task_id"] == "implement":
                    self.availability.append(kwargs["task_context"]["escalation_available"])
                return super().execute(**kwargs)
        compiled = with_node_routing(compile_system(ROOT), "automate", "implement", {"initial_tier": "economy", "escalation_tier": "standard"})
        executor = CapturingExecutor()
        engine = OrchestrationEngine(compiled, self.store, executor)
        run_id = engine.start({"id": "ROUTING-TARGET"})
        engine.decide_gate(run_id, "approved", "test-human", "approved")
        engine.resume(run_id)
        self.assertEqual([True, False], executor.availability)

    def test_existing_workflow_falls_back_to_role_defaults(self):
        compiled = compile_system(ROOT)
        executor = MockRoleExecutor({"implement": ["escalate", "success"]})
        engine = OrchestrationEngine(compiled, self.store, executor)
        run_id = engine.start({"id": "ROUTING-2"})
        engine.decide_gate(run_id, "approved", "test-human", "approved")
        engine.resume(run_id)
        rows = self.store.connection.execute(
            "SELECT requested_tier,selected_tier FROM routing_events WHERE run_id=? AND task_id='implement' ORDER BY id",
            (run_id,),
        ).fetchall()
        self.assertEqual([("standard", "standard"), ("standard", "high_reasoning")], [tuple(row) for row in rows])

    def test_node_can_authoritatively_disable_role_escalation(self):
        compiled = with_node_routing(
            compile_system(ROOT), "automate", "implement",
            {"initial_tier": "standard", "escalation_tier": None},
        )
        executor = MockRoleExecutor({"implement": ["escalate", "success"]})
        engine = OrchestrationEngine(compiled, self.store, executor)
        run_id = engine.start({"id": "ROUTING-3"})
        engine.decide_gate(run_id, "approved", "test-human", "approved")
        result = engine.resume(run_id)
        self.assertEqual("INSUFFICIENT_EVIDENCE", result["state"])
        attempts = self.store.connection.execute(
            "SELECT tier,status FROM task_attempts WHERE run_id=? AND node_id='implement' ORDER BY attempt",
            (run_id,),
        ).fetchall()
        self.assertEqual([("standard", "INSUFFICIENT_EVIDENCE")], [tuple(row) for row in attempts])

    def test_fallback_uses_role_escalation_tier_not_adjacent_tier(self):
        data = compile_system(ROOT).as_dict()
        role = data["registry"]["agents"]["implementer"]
        role["default_tier"], role["escalation_tier"] = "economy", "high_reasoning"
        compiled = CompiledSystem(
            data["schema_version"], data["snapshot_hash"], data["source_hashes"],
            data["registry"], data["workflows"], tuple(data["artifact_types"]),
            data["artifact_contracts"], data["capabilities"],
        )
        engine = OrchestrationEngine(compiled, self.store, MockRoleExecutor({"implement": ["escalate", "success"]}))
        run_id = engine.start({"id": "ROUTING-NONADJACENT"})
        engine.decide_gate(run_id, "approved", "test-human", "approved")
        engine.resume(run_id)
        rows = self.store.connection.execute(
            "SELECT requested_tier,selected_tier FROM routing_events WHERE run_id=? AND task_id='implement' ORDER BY id",
            (run_id,),
        ).fetchall()
        self.assertEqual([("economy", "economy"), ("economy", "high_reasoning")], [tuple(row) for row in rows])

    def test_provider_escalation_is_unavailable_when_node_disables_it(self):
        data = compile_system(ROOT).as_dict()
        role = data["registry"]["agents"]["architect"]
        role["default_tier"], role["escalation_tier"] = "standard", "high_reasoning"
        compiled = CompiledSystem(
            data["schema_version"], data["snapshot_hash"], data["source_hashes"],
            data["registry"], data["workflows"], tuple(data["artifact_types"]),
            data["artifact_contracts"], data["capabilities"],
        )
        node = {"id": "design", "type": "task", "role_id": "architect", "requires": ["work_item"], "produces": ["automation_design", "sources_of_record"], "routing": {"initial_tier": "standard", "escalation_tier": None}, "actions": [{"capability": "repo.read", "resource": "."}, {"capability": "artifacts.read", "resource": "work_item"}, {"capability": "artifacts.write", "resource": "automation_design"}, {"capability": "artifacts.write", "resource": "sources_of_record"}]}
        responses = FakeResponses([json.dumps(artifact_payload(escalate=True)), json.dumps(artifact_payload())])
        provider = OpenAIProvider(OpenAIProviderConfig("synthetic", {"high_reasoning": "high", "standard": "standard"}), SimpleNamespace(responses=responses))
        selected = ProviderRoleExecutor(ContextCompiler(ROOT, compiled), provider)
        engine = OrchestrationEngine(compiled, self.store, RoleDispatchExecutor(selected, MockRoleExecutor(), {"architect"}))
        run_id = str(uuid.uuid4()); now = datetime.now(timezone.utc).isoformat()
        self.store.connection.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?)", (run_id, "automate", compiled.snapshot_hash, "design", "CREATED", now, now))
        engine._artifact(run_id, "work_item", "input", {"id": "ROUTING-PROVIDER"})
        engine._set_state(run_id, "CONTEXT_READY")
        engine._set_state(run_id, "ROUTED")
        engine._execute_task(run_id, node)
        attempts = self.store.connection.execute("SELECT attempt,tier,status FROM task_attempts WHERE run_id=? ORDER BY attempt", (run_id,)).fetchall()
        self.assertEqual([(1, "standard", "INVALID_OUTPUT"), (2, "standard", "COMPLETED")], [tuple(row) for row in attempts])
        provider_rows = self.store.connection.execute("SELECT semantic_validation_status,semantic_rule_ids_json FROM provider_attempts WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        self.assertEqual(["INVALID", "VALID"], [row[0] for row in provider_rows])
        self.assertIn("architect_escalation_unavailable_tier/v1", json.loads(provider_rows[0][1]))
        self.assertEqual(
            [("standard", "standard", "none")] * 2,
            [tuple(r) for r in self.store.connection.execute("SELECT requested_tier,selected_tier,transition FROM routing_events WHERE run_id=? ORDER BY id", (run_id,))],
        )


if __name__ == "__main__":
    unittest.main()
