# claim-id-duplicate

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
      "disposition": "REPRODUCED",
      "evidence": {
        "source": "independent_run",
        "execution_kind": "native_delegation",
        "executed_by_agent_id": "agent-b",
        "ran_in": {
          "repository": "example-org/example-service",
          "base_revision": "1111111aaaaaaa00000000000000000000000000",
          "head_revision": "2222222bbbbbbb00000000000000000000000000",
          "merge_base": "1111111aaaaaaa00000000000000000000000000"
        },
        "tool": "tools/reproduce_claims.py diff-check",
        "tool_versions": {
          "reproduce_claims": "2",
          "python": "3.13.3",
          "git": "2.49.0"
        },
        "exit_status": 0,
        "observed_result": "44 added lines in 2 text files, 0 whitespace errors, 0 entries not checked",
        "population": {
          "unit": "added_line",
          "count": 44,
          "total_found": 44,
          "by_category": {
            "added_line": 44,
            "file": 2,
            "unsupported": 0
          },
          "files": [
            "a.md",
            "b.md"
          ],
          "changed_files": [
            "a.md",
            "b.md"
          ]
        },
        "changed_subset": null,
        "check_config": {
          "core_whitespace": "blank-at-eol,space-before-tab,blank-at-eof",
          "attributes_source": "head_tree",
          "head_gitattributes_with_whitespace": [],
          "attribute_overrides": [],
          "attributes_changed_by_pr": false
        },
        "defect_count": 0,
        "unsupported_count": 0,
        "record_ref": "executor handoff artifact, section claim-C1-record",
        "record_sha256": "209f5571d4fcd3089c1fdee70d6cf2cd202ba913558458ef2687b922156b3578"
      },
      "verifier_assessment": {
        "agent_id": "agent-c",
        "verdict": "SUPPORTED",
        "revision_checked": "2222222bbbbbbb00000000000000000000000000",
        "notes": "inspected the record: head matches, 44 added lines checked, no attribute overrides"
      }
    },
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
      "disposition": "REPRODUCED",
      "evidence": {
        "source": "independent_run",
        "execution_kind": "native_delegation",
        "executed_by_agent_id": "agent-b",
        "ran_in": {
          "repository": "example-org/example-service",
          "base_revision": "1111111aaaaaaa00000000000000000000000000",
          "head_revision": "2222222bbbbbbb00000000000000000000000000",
          "merge_base": "1111111aaaaaaa00000000000000000000000000"
        },
        "tool": "tools/reproduce_claims.py diff-check",
        "tool_versions": {
          "reproduce_claims": "2",
          "python": "3.13.3",
          "git": "2.49.0"
        },
        "exit_status": 0,
        "observed_result": "44 added lines in 2 text files, 0 whitespace errors, 0 entries not checked",
        "population": {
          "unit": "added_line",
          "count": 44,
          "total_found": 44,
          "by_category": {
            "added_line": 44,
            "file": 2,
            "unsupported": 0
          },
          "files": [
            "a.md",
            "b.md"
          ],
          "changed_files": [
            "a.md",
            "b.md"
          ]
        },
        "changed_subset": null,
        "check_config": {
          "core_whitespace": "blank-at-eol,space-before-tab,blank-at-eof",
          "attributes_source": "head_tree",
          "head_gitattributes_with_whitespace": [],
          "attribute_overrides": [],
          "attributes_changed_by_pr": false
        },
        "defect_count": 0,
        "unsupported_count": 0,
        "record_ref": "executor handoff artifact, section claim-C1-record",
        "record_sha256": "209f5571d4fcd3089c1fdee70d6cf2cd202ba913558458ef2687b922156b3578"
      },
      "verifier_assessment": {
        "agent_id": "agent-c",
        "verdict": "SUPPORTED",
        "revision_checked": "2222222bbbbbbb00000000000000000000000000",
        "notes": "inspected the record: head matches, 44 added lines checked, no attribute overrides"
      }
    }
  ],
  "outstanding_human_decisions": []
}
```
