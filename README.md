# AI Quality Platform

## What this is

AI Quality Platform is an experimental, governed multi-agent quality and
reliability system for software and AI-assisted engineering workflows. It is a
portfolio project focused on AI systems engineering, AI quality, multi-agent
orchestration, model routing, runtime governance, and evidence-driven QA.

The repository demonstrates how agent work can be made inspectable and bounded:
roles have explicit responsibilities, workflows and artifacts have typed
contracts, model selection is separated from provider configuration, and human
judgment remains part of high-impact decisions.

## What This Project Demonstrates

### A. Adversarial Testing and Reliability

An approval supplied by a caller must not authorize a gated action. Adversarial
review of the first executable milestone found that a caller could construct an
approval record and bypass that boundary. Investigation traced the trust decision
to caller-supplied approval data. The correction resolves approval authority from
persisted runtime state and checks the run, capability, resource, and current
evidence instead. [Authorization regression tests](tests/test_authorization.py)
exercise forged and stale approvals, a genuine persisted approval, scope
mismatches, and evidence changes; [runtime tests](tests/test_automate_runtime.py)
also check gate invalidation. These are concrete checks of the invariant, not a
claim that every authorization bypass has been eliminated.

### B. Authorization and Governance

[Capability policy](orchestration/authorization.py) is default-deny and scoped by
role, task, and resource. A gate requirement does not itself grant permission.
The runtime binds human approvals to evidence and invalidates stale approvals.
Opt-in provider demonstrations enforce configured request-token and call limits;
usage and cost estimates are recorded when the required data is available.
Spending limits do not substitute for authorization. The
[guarded three-tier evaluation tool](tools/three_tier_evaluation.py) keeps real
execution behind an explicit run mode, an authorization environment variable, and
spend and call caps. Its execution and recovery history, including an interrupted
dispatch and an out-of-scope call, is recorded in
[Provider Execution](docs/wiki-staging/Provider-Execution.md); no
controlled-comparison result is claimed. These are application-level
controls: the runtime remains single-runner, and real side-effect adapters are
not enabled. See [Authorization and Human Gates](docs/wiki-staging/Authorization-and-Human-Gates.md)
and [Provider Execution](docs/wiki-staging/Provider-Execution.md) for the implemented
boundaries and limitations.

### C. Evidence-Based Evaluation

A successful provider request is not sufficient evidence of successful agent
work. The [provider-neutral executor](orchestration/provider_executor.py) checks
the canonical output envelope and artifact schemas, then applies semantic
validation before accepting artifacts. The evidence-bound `qa_intake/v2`
contract is semantically checked so evidence references must resolve against
supplied artifacts and content hashes, and task nodes can declare an
authoritative [routing override](tests/test_node_routing.py). Invalid output can
receive one bounded, evidence-preserving repair attempt. Workflow outcomes include escalation and
insufficient evidence, while persisted artifacts, provider attempts, routing,
and audit events make decisions inspectable. See the [provider tests](tests/test_provider_adapter.py),
[multi-role workflow tests](tests/test_multi_role_workflow.py),
[intake contract tests](tests/test_qa_intake_v2.py), and
[Testing Strategy](docs/wiki-staging/Testing-Strategy.md).

## Why I built it

LLM agents can generate useful work, but production-minded use requires more
than prompts. A trustworthy system also needs explicit boundaries around what an
agent may do, validation of what it returns, evidence for what happened, and a
clear point at which a human must decide.

This project explores those concerns through typed contracts, specialized roles,
default-deny authorization, strict structured outputs, schema and semantic
validation, human gates, durable evidence, audit events, and cost-aware logical
model tiers.

## Current architecture

```mermaid
flowchart TD
    W[Workflow and agent contracts] --> C[Contract validator and compiler]
    C --> R[Single-runner workflow runtime and router]
    R --> I[Authorize artifact reads and declared actions]
    I --> X[Role executor]
    X --> M[Mock executor or provider adapter]
    M --> J[Canonical envelope and artifact validation]
    J --> S[Semantic validation and optional repair]
    S --> O[Authorize artifact writes]
    O --> E[Artifacts and audit events]
    E --> G{Human gate required?}
    G -->|approved| R
    G -->|rejected| K[Explicit rework state]
```

The implemented layers are:

1. Declarative roles, skills, standards, workflows, capabilities, and schemas.
2. Contract validation and immutable compilation with instruction hashes.
3. A provider-neutral, SQLite-backed workflow runtime.
4. Logical model-tier routing and routing telemetry.
5. Default-deny capability and artifact-I/O authorization.
6. Provider-neutral execution with an OpenAI Responses API adapter.
7. Strict provider output plus canonical artifact validation.
8. Semantic cross-field validation and one evidence-preserving repair attempt.
9. Persisted human gates with evidence hashes and stale-gate invalidation.
10. Artifact, provider-attempt, authorization, routing, and event records.

For more detail, see the [staged Architecture Wiki page](docs/wiki-staging/Architecture.md).

## Agent operating model

- **Skills** define reusable workflows and methods.
- **Roles** define specialized responsibilities and handoff expectations.
- **Standards** provide shared rules without duplicating them in every role.
- **The registry** wires roles, skills, standards, capabilities, providers, and
  workflows together in a machine-readable contract.

Routing uses provider-neutral logical tiers: `economy`, `standard`, and
`high_reasoning`. Concrete model IDs come from provider configuration rather
than role or workflow files. The routing policy aims to use the least-expensive
tier that can reliably perform the role, with explicit escalation rules.

## Governance and safety

Implemented safeguards include:

- default-deny capability authorization;
- task- and resource-scoped permissions;
- explicitly gated capabilities;
- approvals resolved from persisted runtime state;
- evidence hashes and stale-gate invalidation;
- provider-neutral canonical artifact validation;
- semantic validation before artifact acceptance;
- bounded repair and escalation behavior;
- provider attempts recorded before network dispatch;
- durable authorization and event telemetry;
- default redaction of raw provider output from inspection;
- OpenAI Responses requests configured with `store=False`;
- no real side-effect/action adapters in the current milestone.

The authorization layer is application-level governance, not an
operating-system sandbox. Filesystem, shell, deployment, publishing, and other
real action adapters require additional isolation work before they are enabled.

## Human-in-the-loop design

Humans are intentionally retained where independent judgment is valuable:
high-risk design approval, release or outward-action approval, subjective
assessment, and unresolved ambiguity. Gate approvals are bound to current
evidence. If evidence changes, approval must be requested again. A rejection
produces an explicit rework transition rather than being misreported as a
runtime crash.

## Real provider milestone

The first real-provider smoke test executed the `architect` role through OpenAI's
Responses API at the provider-neutral `high_reasoning` tier. It produced the
existing `automation_design` and `sources_of_record` artifacts, passed their
canonical schemas, required no repair in the successful run, made no tool calls
or outward actions, and stopped at the human design gate as intended.

No API key or private model response is stored in this repository. Requirements
Analyst and Adversarial Verifier are now real-provider-demonstrated in the
opt-in `qa-provider-demo` workflow. One controlled run preserved a natural
ambiguity escalation and stopped at `INSUFFICIENT_EVIDENCE`; a second reached a
pending human `qa_signoff` gate without auto-approval. QA Intake remains
deterministic and is canonically validated before acceptance. No real
side-effect adapters are enabled, and an economy-tier real-provider role remains
outstanding under Issue #8.

The next milestone is prepared offline through a separate
`qa-three-tier-demo`. It adds authoritative node-scoped logical routing and a
versioned, evidence-bound `qa_intake/v2` contract for a controlled Intake
Analyst economy-tier evaluation. A guarded runner now requires explicit human
authorization, a persistent campaign database, `service_tier=default`, complete
pricing and token budgets, and a derived ceiling within the configured spend
authorization. `--run` and `--run-recovery` can dispatch only when their
guards pass, and `--run-recovery` additionally requires a separate recovery
execution authorization. No economy-tier result is claimed; the current
authorization state is recorded in
[Provider Execution](docs/wiki-staging/Provider-Execution.md).

## Adversarial verification

A dedicated adversarial review of the first executable milestone found trust-
boundary defects despite a green test suite. Findings included a provider-
neutral schema bypass, stale pending-gate evidence, caller-forged capability
approvals, artifact-I/O authorization gaps, missing audit evidence for denied
decisions, unbounded escalation, and provider crash/retry duplication risk.

Those defects were fixed before merge. The episode is intentionally documented:
passing tests are evidence, but they do not prove that a system's guarantees
cannot be bypassed. Adversarial verification is therefore part of the platform's
operating model rather than a final cosmetic review.

## Testing

The validation stack includes:

- repository and contract validation;
- deterministic offline unit and integration tests;
- Python compilation checks;
- adversarial review and targeted negative tests;
- an optional, explicitly enabled real-provider smoke test.

The offline suite is deterministic and needs no credentials. Real-provider tests
are opt-in and are not part of ordinary offline validation.

### CI contract

`.github/workflows/ci.yml` runs one job, `offline-validation`, on every pull
request and on pushes to `main` (Python 3.13, Ubuntu, `contents: read`, no
secrets, no provider requirements, no `OPENAI_API_KEY` or `AQP_*` variables).
It installs `requirements-dev.txt` only, then runs:

```text
python tools/validate_contracts.py
python tools/check_forbidden_paths.py
python -m compileall -q orchestration tools tests
python tools/run_offline_tests.py --min-tests $MIN_TESTS --results-file <runner temp>/offline-test-results.json
python tools/run_offline_tests.py --min-tests $MIN_TESTS --check-results <runner temp>/offline-test-results.json
```

`tools/check_forbidden_paths.py` is a separate, offline step that fails when
`git ls-files` contains private review material (a `.portfolio-review/`
directory at any depth) or `.env`-style files (`.env`, `.env.*`, at any depth;
`.env.example` and `.env.template` are allowed). `.gitignore` is the first line
of defense; the guard is the backstop for force-added files. The guard's
pattern list lives only in that script (`.gitignore` carries its own
ignore patterns). Matching is case-insensitive.

`tools/run_offline_tests.py` uses the same discovery as
`python -m unittest discover -s tests -v`, prints one line
`TEST SUMMARY: ran=N executed=N skipped=N expected_failures=N unexpected_successes=N failed=N errored=N`,
and lists each skipped test with its reason. It fails if any test fails or errors,
or if fewer than `MIN_TESTS` tests were **executed** (`executed = ran - skipped -
expected_failures`), so skipped or expected-failure tests cannot satisfy the
floor. It writes a results file only after the run completes; the separate
"Verify test run completed" step fails if that file is missing, records a failed
run, or records fewer executed tests than the floor, which catches a test process
that exits early (for example `os._exit(0)`). Skips are reported, not forbidden;
review the skip list for any required offline test.

`MIN_TESTS` is defined once, in the job `env` of `.github/workflows/ci.yml`. It is
a floor, not an exact count: when tests are added or removed, set it to the new
`executed=` value (the run prints a `NOTE` when the floor is lower than the
executed count).

Making `offline-validation` a required status check in the "Protect main" ruleset
is an owner action performed after the workflow has run once. Hosted mutation
runs for this workflow are recorded in the pull request that introduces it, once
they exist.

## Repository structure

```text
.agents/       Agent registry, roles, skills, standards, workflows, and schemas
orchestration/ Compiler, context builder, authorization, providers, and runtime
tests/         Offline contract, runtime, authorization, and provider tests
tools/         Validation, demonstrations, and the optional provider smoke test
knowledge/     Working memory plus the lightweight canonical Wiki map
docs/          Publication-ready reviewer and Wiki staging documentation
```

## Roadmap

Tracked follow-up work is deliberately separated from implemented behavior:

- [#2 Run leasing and concurrent resume protection](https://github.com/MiaArmstrong/ai-quality-platform/issues/2)
- [#3 Filesystem path canonicalization](https://github.com/MiaArmstrong/ai-quality-platform/issues/3)
- [#4 Declarative semantic rule registry](https://github.com/MiaArmstrong/ai-quality-platform/issues/4)
- [#5 Configurable warning policy](https://github.com/MiaArmstrong/ai-quality-platform/issues/5)
- [#6 Reusable authorization policy profiles](https://github.com/MiaArmstrong/ai-quality-platform/issues/6)
- [#7 Isolated real action adapters](https://github.com/MiaArmstrong/ai-quality-platform/issues/7)
- [#8 Additional provider-enabled roles](https://github.com/MiaArmstrong/ai-quality-platform/issues/8)

## Status

This is active, experimental portfolio engineering work. It demonstrates a
tested architectural foundation; it is not production-ready software. The
runtime is intentionally single-runner, real side-effect adapters are absent,
and Architect, Requirements Analyst, and Adversarial Verifier have completed
bounded real-provider milestones. An accepted economy-tier real-provider result
remains outstanding.

---

Copyright © 2026 Mia Armstrong. All rights reserved.

See [COPYRIGHT](COPYRIGHT) for usage terms. Some adapted third-party material
is under its own license; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
