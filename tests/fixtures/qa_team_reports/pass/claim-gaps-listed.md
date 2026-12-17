# claim-gaps-listed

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
    "status": "extracted",
    "sources_examined": [
      "synthetic PR description"
    ],
    "extracted_by_stage": "intake"
  },
  "validation_claims": [
    {
      "id": "C1",
      "text": "git diff --check passes on the PR range",
      "source": "synthetic PR description",
      "scope": {
        "kind": "whitespace_diff",
        "files": [
          "docs/guide.md"
        ]
      },
      "expected_result": "no whitespace errors in the lines the PR adds",
      "claimed_population": {
        "category": "added_line",
        "unit": "added_line",
        "count": 44
      },
      "reproduction": {
        "method": "bounded_equivalent",
        "command_provenance": "known_tool",
        "procedure": "python -I tools/reproduce_claims.py diff-check --repository example-org/example-service --base BASE --head HEAD --json",
        "differences": "the author's exact command is not recorded; the tool pins core.whitespace and reads git objects at head, so the working tree is not consulted"
      },
      "disposition": "BLOCKED",
      "reason": "link check blocked: shallow clone",
      "missing_prerequisite": "shallow clone: base revision not fetched"
    },
    {
      "id": "C2",
      "text": "git diff --check passes on the PR range",
      "source": "synthetic PR description",
      "scope": {
        "kind": "whitespace_diff",
        "files": [
          "docs/guide.md"
        ]
      },
      "expected_result": "no whitespace errors in the lines the PR adds",
      "claimed_population": {
        "category": "added_line",
        "unit": "added_line",
        "count": 44
      },
      "reproduction": {
        "method": "bounded_equivalent",
        "command_provenance": "known_tool",
        "procedure": "python -I tools/reproduce_claims.py diff-check --repository example-org/example-service --base BASE --head HEAD --json",
        "differences": "the author's exact command is not recorded; the tool pins core.whitespace and reads git objects at head, so the working tree is not consulted"
      },
      "disposition": "UNKNOWN",
      "reason": "table check ran on an empty population"
    },
    {
      "id": "C3",
      "text": "git diff --check passes on the PR range",
      "source": "synthetic PR description",
      "scope": {
        "kind": "whitespace_diff",
        "files": [
          "docs/guide.md"
        ]
      },
      "expected_result": "no whitespace errors in the lines the PR adds",
      "claimed_population": {
        "category": "added_line",
        "unit": "added_line",
        "count": 44
      },
      "reproduction": {
        "method": "bounded_equivalent",
        "command_provenance": "known_tool",
        "procedure": "python -I tools/reproduce_claims.py diff-check --repository example-org/example-service --base BASE --head HEAD --json",
        "differences": "the author's exact command is not recorded; the tool pins core.whitespace and reads git objects at head, so the working tree is not consulted"
      },
      "disposition": "EXCLUDED",
      "reason": "not material: wording claim only"
    }
  ],
  "outstanding_human_decisions": [
    "C1 link check blocked: shallow clone",
    "C2, table check unknown",
    "C3 excluded as not material"
  ]
}
```
