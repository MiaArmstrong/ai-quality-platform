# single-agent-has-team-fields

Completion claimed: no

Synthetic report for checker tests. No real repository is described.

Stage ledger (agent-reported, not independently verified):

```json
{
  "schema_version": "qa-team-report-ledger/v1",
  "claims_label": "agent-reported, not independently verified",
  "report_kind": "single_agent_review",
  "completion_claimed": false,
  "target": {
    "repository": "example-org/example-service",
    "base_revision": "1111111aaaaaaa",
    "head_revision": "2222222bbbbbbb"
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
  "outstanding_human_decisions": [
    "QA sign-off"
  ],
  "distinct_verifier_claimed": true
}
```
