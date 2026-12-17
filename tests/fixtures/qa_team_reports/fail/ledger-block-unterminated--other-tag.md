# complete-approved

Completion claimed: yes

Synthetic report for checker tests. No real repository is described.

Stage ledger (agent-reported, not independently verified):

```json
{
  "schema_version": "qa-team-report-ledger/v1",
  "claims_label": "agent-reported, not independently verified",
  "report_kind": "team_qa",
  "completion_claimed": true,
  "distinct_verifier_claimed": true,
  "target": {
    "repository": "example-org/example-service",
    "base_revision": "1111111aaaaaaa",
    "head_revision": "2222222bbbbbbb"
  },
  "stages": {
    "intake": {
      "disposition": "RAN",
      "role": "intake_analyst",
      "model": "standard-tier-model",
      "agent_id": "agent-a",
      "execution_kind": "native_delegation"
    },
    "execute": {
      "disposition": "RAN",
      "role": "test_executor",
      "model": "economy-tier-model",
      "agent_id": "agent-b",
      "execution_kind": "native_delegation"
    },
    "verify": {
      "disposition": "RAN",
      "role": "adversarial_verifier",
      "model": "high-reasoning-model",
      "agent_id": "agent-c",
      "execution_kind": "native_delegation"
    },
    "triage": {
      "disposition": "SKIPPED",
      "reason": "no failing check needed classification"
    },
    "qa_signoff": {
      "disposition": "RAN",
      "execution_kind": "human_gate",
      "human_actor": "qa-owner",
      "signoff_outcome": "approved"
    },
    "knowledge_closeout": {
      "disposition": "RAN",
      "role": "knowledge_curator",
      "model": "economy-tier-model",
      "agent_id": "agent-d",
      "execution_kind": "native_delegation"
    }
  },
  "checks": [
    {
      "description": "unit test suite at head revision",
      "execution_kind": "native_delegation",
      "target_executed": true,
      "result": "pass",
      "output_location": "executor handoff artifact, section raw_output",
      "ran_in": {
        "repository": "example-org/example-service",
        "revision": "2222222bbbbbbb"
      }
    }
  ],
  "claims_extraction": {
    "status": "none_found",
    "sources_examined": [
      "synthetic PR description"
    ],
    "extracted_by_stage": "intake"
  },
  "outstanding_human_decisions": []
}
```

Appendix:

```text
{
  "schema_version": "qa-team-report-ledger/v1",
  "claims_label": "agent-reported, not independently verified",
  "report_kind": "team_qa",
  "completion_claimed": false,
  "distinct_verifier_claimed": true,
  "target": {
    "repository": "example-org/example-service",
    "base_revision": "1111111aaaaaaa",
    "head_revision": "2222222bbbbbbb"
  },
  "stages": {
    "intake": {
      "disposition": "RAN",
      "role": "intake_analyst",
      "model": "standard-tier-model",
      "agent_id": "agent-a",
      "execution_kind": "native_delegation"
    },
    "execute": {
      "disposition": "RAN",
      "role": "test_executor",
      "model": "economy-tier-model",
      "agent_id": "agent-b",
      "execution_kind": "native_delegation"
    },
    "verify": {
      "disposition": "RAN",
      "role": "adversarial_verifier",
      "model": "high-reasoning-model",
      "agent_id": "agent-c",
      "execution_kind": "native_delegation"
    },
    "triage": {
      "disposition": "SKIPPED",
      "reason": "no failing check needed classification"
    },
    "qa_signoff": {
      "disposition": "BLOCKED",
      "reason": "awaiting human QA sign-off"
    },
    "knowledge_closeout": {
      "disposition": "BLOCKED",
      "reason": "follows sign-off, which is pending"
    }
  },
  "checks": [
    {
      "description": "unit test suite at head revision",
      "execution_kind": "native_delegation",
      "target_executed": true,
      "output_location": "executor handoff artifact, section raw_output",
      "ran_in": {
        "repository": "example-org/example-service",
        "revision": "2222222bbbbbbb"
      }
    }
  ],
  "outstanding_human_decisions": [
    "QA sign-off",
    "accept or reject verifier concern 1"
  ]
}
