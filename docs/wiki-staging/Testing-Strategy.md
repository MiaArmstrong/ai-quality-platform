# Testing Strategy

## Contract validation

`tools/validate_contracts.py` checks registry and workflow schemas, referenced
files, role/skill/standard dependencies, capabilities, tiers, verdict enums,
required gates, artifact I/O declarations, outcome transitions, and duplicate
IDs or transitions.

## Offline tests

Deterministic mocks test workflow transitions, authorization, gates, persistence,
routing, provider adaptation, canonical and semantic validation, repair,
redaction, and crash recovery without provider network calls. `main` currently
runs 107 offline tests with 0 skipped.

## Continuous integration

The `offline-validation` job (`.github/workflows/ci.yml`) runs on pull requests
and pushes to `main` on Ubuntu with Python 3.13, `contents: read`, no secrets,
and only `requirements-dev.txt` installed. Steps: contract validation,
`compileall -q orchestration tools tests`, then `tools/run_offline_tests.py`,
which performs unittest discovery, prints ran/skipped/failed/errored counts and
each skip reason, and fails if any test fails or fewer than `MIN_TESTS` tests
ran (guard against a vacuous green from broken discovery). `MIN_TESTS` is a
floor set in the workflow; update it to the new `ran=` count when tests are
added or removed. Real-provider tests stay opt-in and never run in CI. Marking
the job as a required check in the "Protect main" ruleset is an owner action.
Mutation verification (failing test, malformed contract, syntax error, zero
tests) is recorded in the introducing pull request.

## Provider smoke testing

Optional OpenAI demonstrations are disabled by default. The Architect smoke path
and the controlled `qa-provider-demo` paths send no tools, perform no outward
actions, and validate their declared artifacts. The multi-role demonstrations
cover both bounded ambiguity escalation and successful progression through
Requirements Analyst, deterministic QA Intake, and Adversarial Verifier to a
pending human `qa_signoff` gate. Provider usage, latency, attempts, repair,
routing, artifact validation, and bounded sanitized results are recorded.

## Adversarial verification

Verification attempts to prove a result wrong: it looks for vacuous tests,
unobserved authoritative state, bypassable authorization, stale evidence,
unsafe recovery, and discrepancies between telemetry and persisted state.

PR #1's adversarial review found multiple trust-boundary defects despite a green
suite. Negative tests and runtime fixes were added before merge. Green tests are
necessary evidence, not proof that the intended guarantees cannot be bypassed.

## Failure classification

Failures are classified as `PRODUCT`, `TEST`, `ORCHESTRATION`, `ENVIRONMENT`, or
`UNKNOWN`. Insufficient evidence must not be converted into a product defect just
to produce a conclusion.
