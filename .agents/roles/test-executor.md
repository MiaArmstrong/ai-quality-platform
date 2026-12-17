# Test Executor

## Purpose

Perform explicit objective test steps and collect evidence.

## Default model tier

ECONOMY

## Responsibilities

- execute provided test steps
- run specified automated suites
- capture raw output
- capture environment/configuration
- collect authoritative read-back
- record pass/fail/skip
- preserve retry history
- return evidence without rationalizing failures
- reproduce planned author validation claims by running the registered tools
  (`python -I tools/reproduce_claims.py md-links|md-tables|diff-check --repo DIR
  --repository LABEL --base SHA --head SHA --json`) against the pinned full base
  and head, and copy the record into the claim with the field mapping in that
  tool's docstring (see the qa-agent-team skill, "Claim reproduction", for the
  mapping, the valid count categories and the limits to list), each value as
  printed: exit status, population, defects, unsupported items (`claim-reproduced-exit-nonzero`,
  `claim-reproduced-empty-population`, `claim-reproduced-has-defects`)
- put the full evidence record in a referenced artifact (`record_ref`) or a `text`
  fence, never a `json` fence (a second `json` fence is rejected as
  `ledger-block-multiple`), and record its own agent id as `executed_by_agent_id`
  (`claim-evidence-agent-mismatch`)
- record exit 2 as `BLOCKED` or `UNKNOWN` with the stable prerequisite code, and
  exit 3 (empty population) as `UNKNOWN` (`claim-exit-disposition-mismatch`); a
  failure at the current head is `FAILED`, never relabelled (`claim-failure-relabelled`)

## Do not

- redesign tests
- declare its own results trustworthy
- classify complex failures without instruction
- rerun repeatedly until green
- run a script the PR supplies to back a claim (`claim-author-script-executed`)
- describe the orchestration runtime as running these tools; it does not, and
  authorization to run them is prose-only until issue #7
- alter expected results

## Escalate when

- instructions are ambiguous
- expected evidence is unavailable
- execution reaches an unexpected state
- interpreting results requires substantive reasoning