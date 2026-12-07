# Testing Strategy

## Contract validation

`tools/validate_contracts.py` checks registry and workflow schemas, referenced
files, role/skill/standard dependencies, capabilities, tiers, verdict enums,
required gates, artifact I/O declarations, outcome transitions, and duplicate
IDs or transitions.

## Offline tests

Deterministic mocks test workflow transitions, authorization, gates, persistence,
routing, provider adaptation, canonical and semantic validation, repair,
redaction, and crash recovery without provider network calls. The merged
multi-role provider workflow remains a regression baseline.

The offline `qa-three-tier-demo` infrastructure adds a controlled three-case
pilot dataset with independent gold rubrics, seeded arm ordering, blinded
verifier context, versioned `qa_intake/v2` evidence references, and persistent
campaign call reservations. It is a demonstration dataset, not a statistically
meaningful benchmark. Real provider evaluation runs only behind the guards
described on the Provider Execution page, which records its execution and
recovery history; no controlled-comparison result is claimed.

## Continuous integration

The `offline-validation` job (`.github/workflows/ci.yml`) runs on pull requests
and pushes to `main` on Ubuntu with Python 3.13, `contents: read`, no secrets,
and only `requirements-dev.txt` installed. Steps: contract validation,
a forbidden-tracked-paths guard (`tools/check_forbidden_paths.py`: fails if
`git ls-files` includes `.portfolio-review/` at any depth or `.env`-style files
other than `.env.example`/`.env.template`; the guard's pattern list lives only in that
script; matching is case-insensitive), `compileall -q orchestration tools tests`, `tools/run_offline_tests.py`, and a
separate verification step.

The test helper performs unittest discovery and prints one
`TEST SUMMARY` line (ran, executed, skipped, expected failures, unexpected
successes, failed, errored) plus each skip reason. `executed = ran - skipped -
expected_failures`. It fails on any failure or error, or when executed tests are
below `MIN_TESTS`, so all-skipped or expected-failure-only runs cannot pass. It
writes a results file only after a completed run; the verification step fails if
the file is missing, unsuccessful, or below the floor, which catches a test
process that exits early. Skips are reported but do not fail the job.

`MIN_TESTS` is a floor defined once in the job `env` of `ci.yml`; raise it to the
new `executed=` value when tests are added or removed. Real-provider tests stay
opt-in and never run in CI. Marking the job as a required check in the "Protect
main" ruleset is an owner action. Mutation verification on GitHub-hosted runners
is recorded in the introducing pull request once those runs exist.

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
