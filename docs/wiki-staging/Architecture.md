# Architecture

## System boundary

AI Quality Platform currently executes the `automate` workflow through a local,
single-runner Python runtime. Declarative contracts define the system; SQLite
stores runtime state and evidence; deterministic mocks are the offline default;
and an OpenAI Responses API adapter is the first real provider implementation.

The runtime does not contain real filesystem, shell, GitHub, Wiki, deployment,
or ticket-writing adapters. Capability authorization is application-level
governance and is not an operating-system sandbox.

## Contract layer

`.agents/agent-registry.yaml` connects roles, skills, standards, workflows,
capabilities, schemas, routing policy, and provider configuration. Versioned JSON
Schemas validate those documents. `orchestration/compiler.py` validates and
freezes them into a compiled snapshot with SHA-256 hashes for every referenced
instruction source.

The active artifact-contract document is explicitly versioned. The
`qa_intake/v2` migration retains the stable `qa_intake` artifact type while
adding typed, hash-bound evidence; the v0.1.0 v1 contract remains in the
repository as provenance rather than being silently overwritten.

Provider execution fails when a live role, skill, or standard no longer matches
the compiled hash. This prevents a run from silently consuming new instructions
under an older snapshot identity.

## Runtime and persistence

The runtime advances nodes through explicit transitions, records artifacts as
canonical JSON, and maintains an append-only event history alongside mutable
state projections. Provider attempts are committed as `IN_PROGRESS` before
dispatch and finalized after response or failure. An unresolved network attempt
blocks automatic retry; v1 can explicitly abandon it and fail the run.

The current runtime is intentionally single-runner. Leases, state-version
compare-and-swap, and concurrent resume protection are tracked in issue #2.

## Routing and execution

Roles select provider-neutral tiers: `economy`, `standard`, or
`high_reasoning`. Provider configuration resolves a tier to a concrete model.
Selected provider-backed roles use the provider-neutral executor; other roles
remain deterministic mocks.

Provider service tier is configuration-aware. The guarded three-tier campaign
fails closed unless the effective Responses processing tier is explicitly
`default`; it does not rely on omitted or `auto` behavior.

Task nodes may override a role's logical initial and escalation tiers. The
compiler validates the transition, and the resulting effective policy drives
routing, escalation, semantic availability, and telemetry.

Provider authorization is command-scoped as well as quota-scoped. Normal
campaign execution and linked-replacement recovery use distinct entrypoints and
cannot compose their authorization inputs. Every provider attempt is checked
before preparation and again immediately before dispatch against an explicit
scope binding the run key, role, task, tier, concrete model, and attempt number.
Aggregate call and spend headroom never authorizes an attempt outside that
scope.

Recovery-only execution processes the single reconciled run and returns
`RECOVERY_SCOPE_COMPLETE` after its accepted result or human gate. It never
returns to paired-case iteration or the natural workflow. Attempt 2 additionally
requires the runtime-issued repair context from a repairable attempt-1 result.

A persisted reconciliation is durable evidence, not execution permission.
Recovery execution requires a separate exact-schema authorization carrying a
unique ID, issuance and expiry timestamps, human approval identity, complete
scope hashes and execution limits. Its lifetime may not exceed 60 minutes;
timestamps must be UTC, expiry is exclusive, and issuance more than 30 seconds
in the future is refused without extending the expiry.

The additive `campaign-recovery-authorization-v3` schema stores immutable
authorization payloads and append-only lifecycle events. State is derived as
`ACTIVE`, `CONSUMED`, `REVOKED`, or `EXPIRED`. Revocation serializes with
dispatch, and replacement consumption is committed atomically with the
reservation's transition to `DISPATCHED`. Preparation alone does not consume
permission. Repair uses separate persisted grant and consumption events derived
from the consumed replacement's repairable result; it never reopens replacement
authority.

## Validation chain

Provider responses pass through this acceptance sequence:

1. response envelope validation;
2. canonical artifact schema validation;
3. semantic cross-field validation;
4. one repair attempt when the violation is repairable;
5. authorization of each artifact write;
6. artifact persistence and downstream workflow transition.

Invalid attempts remain local evidence and are not accepted as workflow
artifacts.

The historical `explicit-calculator:B:intake_analyst:1` reservation is retained
as `UNAUTHORIZED_SCOPE_EXECUTION`. It remains part of reliability, exposure,
and known-cost accounting, but is excluded from controlled-comparison evidence
and authorized model-quality conclusions.

## Human gates

Gate requests bind active artifacts by ID and content hash. Approval is checked
against active evidence immediately before it is recorded. Changed evidence
stales the gate and requires a new decision. Rejection follows an explicit
rework transition.

Provider campaign runs use temporary runtime databases, so their durable
campaign report is an immutable historical snapshot rather than a writable gate
record. A separately migrated `campaign_gate_dispositions` table can append one
final human disposition for an exact stored gate. The record binds the campaign
run, scenario, arm, historical workflow and gate identities, canonical gate
evidence and verifier hashes, and the byte-exact report snapshot hash. Effective
state is derived from the original snapshot plus that human record; the report
is never rewritten. A disposition is evidence only: it does not authorize a
provider call, campaign continuation, recovery, or automatic rework.

## Extension points

- additional provider adapters behind the neutral provider interface;
- additional provider-enabled roles with canonical output contracts;
- isolated action adapters behind capability checks;
- workflow warning policies and future semantic rule registration;
- concurrency controls for multiple runtime workers.

## Intentionally absent

- concurrent workers or distributed scheduling;
- OS-level sandboxing;
- real side-effect adapters;
- autonomous merge, deploy, or publication;
- broad provider enablement for every registered role.
