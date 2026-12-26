# Provider Execution

## Neutral interface

Provider requests carry role-scoped instructions, skills, standards, task and
workflow context, input artifacts, logical model tier, output contract,
authorization context, source hashes, attempt number, and repair context. Model
access does not grant tools or action capabilities.

## OpenAI adapter

The first adapter uses OpenAI's Responses API and strict Structured Outputs. It
projects canonical schemas onto the provider-supported schema subset, rejects
incompatible schemas locally, and sends no model tools. Requests explicitly set
`store=False`, which disables Responses application-state storage but does not
override broader documented provider retention or abuse-monitoring controls.

## Validation and repair

The provider-neutral boundary never trusts adapter-reported validity. It checks
the execution envelope and each canonical artifact contract before semantic
validation. Architect semantic rules currently reject contradictory escalation
state and escalation requests when no higher tier exists.

Repairable invalid output receives one repair attempt. The original and repaired
responses remain distinct local evidence. Artifacts are accepted only after both
schema and semantic validation pass.

## Attempt lifecycle and telemetry

Network attempts receive a correlation ID and are committed as `IN_PROGRESS`
before dispatch. They finalize with provider/model identity, response ID,
latency, token usage, validation results, repair status, source hashes, and safe
errors. An unresolved attempt is not automatically retried.

Default inspection omits raw provider output. Raw evidence remains local SQLite
data and is ignored by source control.

## Current milestone

Architect has completed a successful real-provider, reasoning-only smoke test
producing `automation_design` and `sources_of_record`, with no tools, outward
actions, or repair. Requirements Analyst and Adversarial Verifier are also
real-provider-demonstrated through the opt-in `qa-provider-demo`; QA Intake is a
canonically validated deterministic step. Other roles remain mock-backed unless
explicitly enabled. No accepted economy-tier evaluation result exists: a campaign
authorization was issued and a real arm-B Intake Analyst call
(`explicit-calculator:B:intake_analyst:1`, attempt 1, whose campaign route
begins at the economy tier) did occur, but it ran outside the authorized scope,
is recorded as `UNAUTHORIZED_SCOPE_EXECUTION` (see the recovery incident
below), and is excluded from controlled-comparison and model-quality results.
No economy-tier result is claimed. As of 2026-12-07 (owner statement), no
real-execution authorization (campaign or recovery) is outstanding.

The opt-in multi-role demo enforces configured request budgets before dispatch:
32,000 estimated compiled input tokens and 4,096 output tokens per request.
Input estimation uses `tiktoken` with a protocol-overhead allowance and is not
claimed to equal server accounting. Requests are rejected rather than truncated.
Observed cost telemetry distinguishes normal input, cached reads, cache writes,
and output when all required usage fields are available; otherwise cost is null.

## Controlled multi-role evidence

The first controlled run intentionally supplied ambiguous divide-by-zero
behavior. The standard Requirements Analyst naturally requested escalation,
the high-reasoning Requirements Analyst found no responsible resolution and
requested further escalation, and the runtime stopped at
`INSUFFICIENT_EVIDENCE` because no higher tier was available. It made two
provider calls and recorded an observed estimated cost of `$0.0993205`. QA
Intake, Adversarial Verifier, and the human gate were not reached.

The second controlled run supplied an explicit `DIVIDE_BY_ZERO` product
decision. Requirements Analyst succeeded through Terra, deterministic QA Intake
passed canonical validation, and Adversarial Verifier succeeded through Sol.
The workflow stopped at the pending human `qa_signoff` gate; the gate was not
auto-approved. It made two provider calls and recorded 5,935 input tokens, 3,173
output tokens, 5,929 cache-write tokens, 43,933 ms provider latency, and an
observed estimated cost of `$0.0694375`, with no repairs, escalations, or
validation failures. Artifact fields lost from the original truncated sanitized
report are intentionally not reconstructed.

Demo reporting now extracts a bounded non-sensitive summary before temporary
SQLite cleanup. It includes accepted canonical verdicts and selected findings,
verifier conclusions, gate-bound artifact/evidence hashes, workflow/gate state,
and aggregate telemetry. It excludes raw provider output, recursively bounds
selected detail, and explicitly falls back to priority fields if the full
sanitized report would exceed its size limit.

These demonstrations did not enable real filesystem, shell, GitHub, Wiki,
deployment, ticketing, or other side-effect adapters. The runtime remains
single-runner.

## Three-tier evaluation preparation

`qa-three-tier-demo` is a separately gated evaluation path. Its
Intake node uses authoritative provider-neutral routing from `economy` to at
most `standard`, while Requirements Analyst and Adversarial Verifier retain
their established routing. The stable `qa_intake` artifact type now uses the
explicitly versioned `qa-intake/v2` shape; the public v1 contract remains as
provenance. Typed evidence references bind claims to supplied artifact paths and
active content hashes.

The approved architecture caps the three-case paired pilot plus one later
natural run at 29 calls through persistent campaign accounting. Its runner
requires an explicit execution flag, an explicit persistent campaign database,
`service_tier=default`, complete finite pricing, and a derived conservative
ceiling within the configured spend authorization. `--preflight-only` cannot
dispatch even when the flag is present. None of these controls constitutes a
real execution authorization, and Issue #8 remains open.

At the pricing verified for this controlled pilot, the derived ceiling is
$5.0847488 against a proposed $6.00 human spend authorization. The ceiling is
recalculated from configuration and legal call paths; it is not a permanent
runtime constant. Sanitized completed-run summaries and reservation costs may
be retained in the explicit campaign database, while raw provider output stays
in temporary per-run storage and is not copied into campaign accounting.

If the runtime issues a repair attempt that the fixed campaign attempt plan does not allow (for example an economy-tier Intake repair), the attempt is refused before any reservation or dispatch, the run is persisted as a sanitized `FAILED_INCOMPLETE` report with its paid attempts still accounted, and the campaign stops cleanly with `CAMPAIGN_STOPPED_OUT_OF_SCOPE_REPAIR`. A restart recognises that report and dispatches nothing. Flag, spend, ceiling and authorization refusals still abort.

Campaign run reports keep every authorized attempt (up to eight per run) with its token, latency, validation and repair fields, and `detail_truncated` is true whenever a projected list or text field was shortened. The forbidden-claim check scans every free-text field of the `qa-intake/v2` contract, not only descriptions.

Retry after a crash before dispatch (issue #38). A `RESERVED` row is committed
before the request is prepared and becomes `DISPATCHED` only just before the
provider call, so a `RESERVED` row at restart means no request was sent. On
restart the run's `RESERVED` rows are marked `ROLLED_BACK` and the run is
retryable. The retry reserves the same attempt under a new key,
`{run_key}:{role}:{attempt}:retry:{n}` (the first free `n`, found by exact
existence probes), instead of colliding with the old key. The old row is kept
as `ROLLED_BACK` audit history, is never counted toward any call, tier, run or
spend cap, and the new row keeps the original `attempt` number so scope checks
are unchanged. There is no retry limit because these retries are free; reports
show the number of rolled-back reservations as `rolled_back_reservations`.
`DISPATCHED` and `FINALIZED` rows still block automatic retry. An active
(non-`ROLLED_BACK`) row for the same run, role and attempt refuses a second
reservation. A recovery run never allocates a retry key: if its reservation key
already exists it fails closed and needs manual review. The check, key
allocation and insert, and the resume read and sweep, each run in one
`BEGIN IMMEDIATE` transaction. The explicit assumption is that one process
writes a campaign database at a time. Every subcommand reports an
SQLite error as its class name plus a classification (`ENVIRONMENT` for a locked
or busy database, otherwise `UNKNOWN`), never SQL text, values or paths (only
the tool's own append-only and immutability trigger messages are shown), exits
non-zero, and prints no traceback. A `CampaignBudgetExceeded` refusal in any
subcommand is printed as its own message, as on `--run`. The closing note
depends on the command: `--run` and `--run-recovery` warn that the database may
hold an unresolved dispatched attempt and to run `--preflight-only` before
retrying; the state-writing commands (the `--apply-*` migrations,
`--record-gate-disposition`, `--revoke-recovery-authorization`,
and `--record-reconciliation`) note that the command makes no provider call and to
run `--preflight-only` to inspect campaign state; the dry-run
commands (which open an existing database read-only with `?mode=ro`; the recovery binding preview opens none), the read-only `--gate-disposition-binding`, and `--preflight-only` itself add no note.

`--gate-disposition-binding`, `--record-gate-disposition`, `--revoke-recovery-authorization`, and `--record-reconciliation` only make sense against an existing campaign database, so they open it with `CampaignCoordinator(..., must_exist=True)`: SQLite read-write mode (`?mode=rw`), which never creates a file. A missing `--campaign-db` path, a missing parent directory, or an existing zero-byte file is refused with `campaign database not found: --campaign-db must point to an existing campaign database` (no path is printed), exits non-zero, and leaves the filesystem unchanged. A path that exists but cannot be opened read-write (a directory, denied permissions, or a UNC/network path, which the `file:` URI form does not support) is refused with a separate `campaign database could not be opened` message instead. `--run` and `--run-recovery` still use the default constructor, which creates a new campaign database at a missing path.

The first authorized campaign dispatch ended with a connection error after its
Sol reservation was durably marked `DISPATCHED`. Provider receipt and cost are
unknown, so automatic retry of a `DISPATCHED` (or `FINALIZED`) attempt remains
forbidden and observed cost remains null.
Recovery support is deliberately additive: a separately authorized schema
migration can add immutable human-reconciliation and replacement-link records
without changing the original reservation. The only defined exception treats
that dispatch as one consumed call and Sol exposure with `$0.241920`
conservative exposure, and permits one explicitly linked replacement under
revised maxima of 30 calls, 17 Sol exposures, and `$5.3266688`. Migration,
reconciliation, and replacement dispatch each require distinct human review;
the normal campaign flag, API key, database row, or spend headroom cannot grant
recovery authorization. The interrupted attempt remains reliability evidence
and is never scored as model-quality evidence.

Linked replacement execution uses the distinct `--run-recovery` command. The
command requires both the durable reconciliation JSON and a separately issued
ephemeral `AQP_OPENAI_THREE_TIER_RECOVERY_EXECUTION_JSON` authorization; the
legacy boolean recovery flag cannot authorize execution. It does not derive
authority from the normal campaign flag.
It binds every preparation and dispatch to the approved reconciliation, run,
role, task, tier, concrete model, and attempt identity, then terminates with
`RECOVERY_SCOPE_COMPLETE` at the accepted result or pending human gate. A repair
attempt is allowed only when the runtime supplies the repair context produced by
the replacement's repairable validation failure.

Execution authorizations have exact fields, unique IDs, UTC `issued_at` and
`expires_at`, and a maximum lifetime of 60 minutes. A 30-second future-issuance
allowance handles local clock precision but never extends expiry. The v3
authorization migration is explicit and additive. Dispatch atomically records
both `DISPATCHED` and `CONSUMED`; provider ambiguity therefore remains consumed
and cannot be replayed. Human revocation is append-only and is rechecked before
preparation and at the serialized dispatch boundary. A copied JSON document
cannot reactivate an expired, revoked, consumed, or conflicting authorization.

The initial recovery was mistakenly invoked through the full campaign runner.
After the authorized arm-A replacement completed, that runner continued into
arm B and finalized `explicit-calculator:B:intake_analyst:1`. The reservation is
preserved and reported as `UNAUTHORIZED_SCOPE_EXECUTION`: it counts toward
reliability, exposure, and known cost, while remaining ineligible for controlled
comparison and model-quality conclusions. Remaining aggregate quota or spend
headroom did not authorize that call.

The follow-up `campaign-reconciliation-limits-v2` migration is also explicit
and additive. It extends the immutable reconciliation row with the original
Terra and Luna limits, the original conservative campaign maximum, and the
revised Terra and Luna limits. Exact types, constraints, prerequisite schema,
zero pre-existing reconciliation rows, and both migration markers are checked
before use. Normal campaign startup never applies either recovery migration.

### Recovery incident closeout snapshot

The authoritative campaign database was read back after the separately approved
`campaign-recovery-authorization-v3` migration. The migration added only the
immutable authorization table, append-only lifecycle-event table, their indexes
and triggers, and the migration audit marker. It created no authorization or
lifecycle event, so no provider execution is authorized by the migrated state.

The original arm-A reservation remains `DISPATCHED` with unknown observed cost.
Its reconciled replacement remains linked and `FINALIZED`; the accepted response
is canonically and semantically valid, but its adversarial-verifier verdict is
`INSUFFICIENT_EVIDENCE`. Critical coverage retention is zero, arithmetic and
divide-by-zero are recorded as critical omissions, and the bound `qa_signoff`
gate remains pending. This evidence supports human-directed rework rather than
automatic approval.

> Note on the coverage figure (issue #40): the zero retention above was computed
> under the original exact-label method (`test_area` had to equal the hidden
> scenario ID), so it may be a false negative. It cannot be re-scored
> authoritatively: the stored report drops `evidence_refs` and the per-run runtime
> store was deleted after the run. The rework conclusion rests on the Verifier's
> `INSUFFICIENT_EVIDENCE` verdict, not on the coverage number. Later evaluations
> carry `coverage_method`; see Testing Strategy.

The subsequently finalized arm-B intake reservation remains historical incident
evidence. Reporting must label it `UNAUTHORIZED_SCOPE_EXECUTION`, include its
exposure and observed cost in reliability and campaign accounting, and exclude
it from controlled-comparison and model-quality results. Its campaign run stays
`PENDING`; neither that status nor available budget or quota is permission to
resume it.

Temporary runtime cleanup means a pending gate embedded in a completed campaign
report cannot later be decided through `WorkflowRuntime.decide_gate()`. The
report remains immutable provider/runtime evidence. The explicit additive
`campaign-gate-dispositions-v4` migration provides a dedicated append-only
human-decision record without altering that snapshot. It binds the exact gate,
artifact-evidence hashes, verifier hash, and raw report hash and permits one
final `APPROVE`, `NEEDS_REWORK`, or `REJECT` disposition per gate instance.
Reporting shows historical pending state, the separate human disposition, and
the derived effective state together. `NEEDS_REWORK` derives
`REWORK_REQUIRED`; it never runs rework or grants execution authority.
