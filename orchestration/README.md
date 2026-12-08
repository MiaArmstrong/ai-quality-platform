# Executable Orchestration Vertical Slice

This package compiles and executes provider-neutral workflows. `automate`
remains the default; `qa-provider-demo` is an explicit opt-in multi-role slice.
The deterministic mock remains the offline default; selected read-only roles
can be routed through a provider adapter.

It intentionally does not contain action adapters, real shell/test execution,
filesystem mutation, Wiki writes, ticket writes, or deployment behavior.

## Provider adapter

`ExecutionRequest` and `ExecutionResult` are vendor-neutral. The context compiler
loads only the selected role, declared skills and standards, supplied artifacts,
workflow/authorization context, and output contract. It records SHA-256 hashes
for every contributing instruction file. Execution fails if a live instruction
file no longer matches the compiled snapshot; a run never silently consumes a
newer role, skill, or standard under an older snapshot hash.

The OpenAI adapter uses the Responses API with strict JSON Schema output per the
official [Structured Outputs guide](https://developers.openai.com/api/docs/guides/structured-outputs).
The provider-neutral executor validates the response envelope and every canonical
artifact contract again without trusting adapter-reported validation results.
Validation order is envelope, canonical artifact schemas, semantic rules, then
artifact acceptance. It preserves malformed originals and errors,
and permits one explicit repair attempt. An `escalate` result creates a new
attempt only through a registry-approved tier transition.

Schema-valid provider output then passes through a provider-neutral semantic
validation stage before any artifact is accepted. Semantic findings use the
versioned `.agents/schemas/semantic-validation-result.v1.schema.json` contract
with `VALID`, `INVALID`, and `WARNING` results. `INVALID` repairable output is
preserved as provider-attempt evidence and receives the same single repair
opportunity; artifacts are persisted only after schema and semantic validation
both pass. Failed repair leaves the workflow in `FAILED` with both raw responses,
structured findings, triggered rule IDs, and repair telemetry retained.

The initial Architect rules reject a successful result that simultaneously sets
`automation_design.escalation_requested` and reject escalation requests when the
registered Architect role has no higher tier. This prevents highest-tier
escalation requests from being silently ignored.

Before any request, the adapter projects canonical contracts onto OpenAI's
documented Structured Outputs subset and validates every nested object,
required field, and keyword. Constraints not supported by the provider (such as
`minLength`) remain in the canonical contract and are enforced after response;
unsafe composition keywords fail locally. The request explicitly sets
`store=False`, which disables Responses application-state storage. This does not
make claims beyond the provider's documented retention and abuse-monitoring
controls. Provider errors expose only status, error type/code, parameter,
request ID, and a sanitized bounded message.

Model access grants no tool or action authority. The adapter exposes no tools;
declared actions are independently checked by `AuthorizationService`. This is
an application-level control, not an OS sandbox.

Install the optional dependency with `pip install -r requirements-provider.txt`.
Configure logical tiers without putting model IDs in roles or workflows:

```text
OPENAI_API_KEY=<secret>
AQP_OPENAI_MODEL_ECONOMY=<model-id>
AQP_OPENAI_MODEL_STANDARD=<model-id>
AQP_OPENAI_MODEL_HIGH_REASONING=<model-id>
AQP_OPENAI_MAX_INPUT_TOKENS=32000
AQP_OPENAI_MAX_OUTPUT_TOKENS=4096
AQP_OPENAI_SERVICE_TIER=<optional: e.g. default>
AQP_OPENAI_PRICING_JSON={"<model-id>":{"input_per_million":0,"cached_input_per_million":0,"cache_write_per_million":0,"output_per_million":0}}
```

Telemetry records provider, model, latency, attempt, input/output tokens, cached
read and cache-write tokens when available, semantic-validation status/findings/rule IDs, repair
attempt/success, and cost only when pricing is explicitly configured.

The multi-role slice records repair and real upward escalation as distinct
attempts and routing events. Requirements Analyst is capped at initial + one
repair + one upward escalation (three calls). Adversarial Verifier is capped at
initial + one repair (two calls) and cannot self-escalate at `high_reasoning`.
Optional `AQP_OPENAI_PRICING_JSON` rates distinguish normal input, cached input,
cache-write input, and output tokens per million. Observed estimates remain null
when required pricing or usage data is absent.

Provider request budgets are configured through `AQP_OPENAI_MAX_INPUT_TOKENS`
and `AQP_OPENAI_MAX_OUTPUT_TOKENS`. Output limits are sent as Responses API
`max_output_tokens`. Compiled input is checked before dispatch with `tiktoken`
plus a fixed protocol-overhead allowance; this is a deterministic local estimate,
not exact server token accounting. Over-budget requests are not truncated or sent.
The multi-role demo requires 32,000 input and 4,096 output tokens per request.
Its conservative cost ceiling is a preflight planning value, distinct from
observed attempt cost.

The controlled multi-role demonstrations exercised both a natural ambiguity
path ending in `INSUFFICIENT_EVIDENCE` and a successful path through
Requirements Analyst, deterministic QA Intake, and Adversarial Verifier to a
pending `qa_signoff` gate. The gate was not auto-approved. Before temporary
SQLite cleanup, the demo emits a bounded sanitized summary of accepted verdicts,
selected findings, gate evidence hashes, state, and telemetry. Raw provider
output is excluded from this summary. No side-effect adapters are enabled, the
runtime remains single-runner, and an accepted economy-tier real-provider
result remains outstanding.

The optional smoke test is disabled by default and runs one harmless, read-only
Architect task with no tools or outward actions. Success requires both declared
Architect artifacts (`automation_design` and `sources_of_record`) to pass their
individual contracts. The smoke test permits one initial provider attempt and
one repair attempt only for invalid structured output; Architect does not escalate:

```text
$env:AQP_RUN_OPENAI_SMOKE='1'
python tools/smoke_openai_provider.py
```

## Commands

```text
python -m orchestration validate
python -m orchestration compile
python -m orchestration --db runtime.db start --work-item "Example work item"
python -m orchestration --db runtime.db inspect <run-id>
python -m orchestration --db runtime.db approve <run-id> --by <person> --reason <reason>
python -m orchestration --db runtime.db reject <run-id> --by <person> --reason <reason>
python -m orchestration --db runtime.db resume <run-id>
python -m orchestration --db runtime.db abandon-attempt <run-id> <correlation-id> --by <person> --reason <reason>
```

Gate decisions and resumes are separate commands so approval never implicitly
executes downstream work. SQLite holds runtime metadata and an append-only event
ledger. Tables such as `provider_attempts` are mutable projections of current
attempt state, while lifecycle events are the historical record. Artifact
payloads and raw provider evidence are local canonical JSON in SQLite for this
slice; default CLI and smoke inspection omit raw provider output. The schema
leaves room for future file-backed large artifacts.

The current runtime is deliberately single-runner and non-concurrent. It does
not provide leases or concurrent resume safety. An unresolved `IN_PROGRESS`
network attempt blocks automatic resume and requires explicit recovery so a
paid request is not silently duplicated. The only v1 recovery operation marks
that attempt abandoned and the run failed; it never retries the request.

## Demonstration

```text
python tools/demo_automate.py --db demo.db
```

The demonstration rejects and reworks both the design and release gates before
reaching `COMPLETED`.

## Authorization decisions

`authorization.py` evaluates role, capability, resource, task scope, and current
gate approvals loaded from SQLite runtime state. Callers cannot manufacture a
trusted approval. Gate provenance includes gate/run/type, policy version,
capability, resource hash, current evidence hashes, and non-stale approved
status. It returns `ALLOW`, `DENY`, or `REQUIRE_GATE` without performing
the requested action. The mock executor checks every action declared by a
workflow task. Required artifact reads and produced artifact writes are
independently authorized at the runtime boundary, and every decision is durably
recorded before a denial or gate requirement aborts execution.

Repository writes can be limited to task-authorized path prefixes; command
execution is limited by command category; and Wiki/external operations can be
limited by external-system category. Stale approvals and approvals for another
resource, capability, or policy version do not authorize an action.

Prompt instructions are not sufficient security boundaries because a model can
misinterpret or disregard prose. Future real adapters must enforce these machine
decisions immediately before acting.

```text
python tools/demo_authorization.py
```

## Guarded three-tier evaluation preparation

`python tools/three_tier_evaluation.py --preflight-only` reports the separately
gated three-case pilot plan, authoritative `economy -> standard` Intake routing,
legal 29-call campaign mix, and pricing-derived conservative ceiling. It cannot
start provider execution. The separate `--run --campaign-db <explicit-path>`
mode additionally requires `AQP_RUN_OPENAI_THREE_TIER_EVAL=1`, an authorized
spend ceiling, complete pricing and token configuration, and explicit
`service_tier=default`. Campaign reservations are persisted outside temporary
per-run databases, and expansion cases remain unauthorized.

Recovery is intentionally a separate command boundary:

```text
python tools/three_tier_evaluation.py --run-recovery --campaign-db <explicit-path>
```

It requires the durable `AQP_OPENAI_THREE_TIER_RECOVERY_JSON` reconciliation
and a separately issued exact-schema
`AQP_OPENAI_THREE_TIER_RECOVERY_EXECUTION_JSON`. The latter has a unique ID,
UTC issuance/expiry, a maximum 60-minute lifetime, and all approved scope and
budget fields. Normal `--run` refuses recovery inputs, and the legacy boolean
recovery flag is not authority. Recovery-only execution checks the exact run,
role, task, tier, model, and attempt scope before preparation and immediately
before dispatch, allows only a result-bound persisted attempt-2 repair, and stops with
`RECOVERY_SCOPE_COMPLETE` at the accepted result or human gate. Aggregate
campaign headroom is never treated as execution authority.

Authorization lifecycle state requires the explicit additive v3 migration:

```text
python tools/three_tier_evaluation.py --recovery-authorization-migration-dry-run --campaign-db <explicit-path>
python tools/three_tier_evaluation.py --apply-recovery-authorization-migration --campaign-db <explicit-path> --migration-approval-reference <approval> --human-actor <actor>
```

The apply command is a separately gated action; normal startup never applies
the migration. Revocation uses `--revoke-recovery-authorization` with the exact
authorization ID, actor, UTC timestamp, and a reference or reason.

Campaign gate decisions that outlive temporary runtime cleanup use a separate
explicit additive migration and never rewrite `campaign_runs.report_json`:

```text
python tools/three_tier_evaluation.py --gate-disposition-migration-dry-run --campaign-db <explicit-path>
python tools/three_tier_evaluation.py --apply-gate-disposition-migration --campaign-db <explicit-path> --migration-approval-reference <approval> --human-actor <actor>
python tools/three_tier_evaluation.py --gate-disposition-binding --campaign-db <explicit-path> --campaign-run-key <run-key>
```

After separate human approval, `--record-gate-disposition` consumes an exact
`AQP_CAMPAIGN_GATE_DISPOSITION_JSON` document. It appends one immutable decision
bound to the historical gate/evidence/verifier/report hashes. It cannot call a
provider, resume a campaign, or execute rework. Effective state is always the
immutable runtime snapshot plus the append-only human disposition.
