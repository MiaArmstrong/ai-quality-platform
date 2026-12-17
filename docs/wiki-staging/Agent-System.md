# Agent System

## Contract types

- **Roles** define specialized responsibilities, evidence expectations, model
  tier defaults, escalation behavior, and handoffs.
- **Skills** define reusable workflows and may depend on other skills or shared
  standards.
- **Standards** hold shared engineering and QA rules that roles should not copy.
- **The registry** provides machine-readable wiring, stable IDs, capabilities,
  dependencies, routing policy, providers, and workflow references.
- **Workflow definitions** describe nodes, role ownership, required and produced
  artifacts, gates, declared actions, and allowed transitions.

## Context and handoffs

Front-door roles gather broad context and produce Sources of Record so downstream
roles can open authoritative files instead of rediscovering the entire system.
The context compiler loads only the selected role, its skill and standard
dependencies, supplied artifacts, workflow context, authorization context, and
output contract.

## Model tiers

`economy`, `standard`, and `high_reasoning` are logical, provider-neutral tiers.
Concrete model names belong in environment/provider configuration. Roles should
use the least-expensive tier that can reliably perform their responsibility and
escalate only through registered transitions.

## Human independence principle

Related models can share blind spots. Agent review is useful but is not treated
as independent human judgment. High-impact design and release decisions preserve
explicit human gates, with both the proposal and adversarial evidence available
for review.

## Current execution status

The `automate` workflow remains the default executable provider-neutral runtime.
The opt-in `qa-provider-demo` workflow has now demonstrated real-provider
Requirements Analyst and Adversarial Verifier steps around a canonically
validated deterministic QA Intake step. A controlled negative path stopped on
unresolved requirement ambiguity after bounded escalation; a controlled
positive path reached a pending human `qa_signoff` gate, which was not
auto-approved. The runtime remains single-runner, no real side-effect adapters
exist, and registry presence alone still does not imply real-provider use.

The separate `qa-three-tier-demo` prepares a bounded Intake Analyst
economy-tier evaluation while retaining `qa-provider-demo` as the
deterministic-intake regression baseline. Its tool can dispatch real provider
calls only under separate human authorization; no economy-tier evaluation
result is claimed (see the Provider Execution page).

## Host limitation: native-host QA Agent Team runs

Repository controls (workflow definitions, the orchestration runtime, schemas and
checks) apply only after a run enters them. They cannot intercept a host
conversation that never enters the workflow, so an explicit team QA request can
still become a single-agent review in the host application. The root cause of
that non-entry in the original incident (#13) is **UNKNOWN**.

Consequences:

- #13 acceptance criteria 1-3 (skill/workflow activation recorded before review;
  dispatch evidence for intake, execution and a distinct verifier) remain
  **unmet for native-host runs**. They are blocked on host capability. They are
  not re-scoped or dropped.
- As a labeled mitigation, the `qa-agent-team` skill instructs every team QA
  report to end with a stage ledger (shape:
  `.agents/schemas/qa-team-report-ledger.v1.schema.json`). A host run that never
  loads the skill (the #13 failure mode) will not produce one, and a missing
  ledger must not be read as anything. The ledger is written by the reporting
  agent and is labeled `agent-reported, not independently verified`. It is a
  claim, not evidence, and does not close the criteria above.
- `tools/check_qa_team_report.py` is an offline checker for overclaiming reports
  (#58). It validates the ledger schema, then rejects cross-field overclaims
  (completion with a missing or non-human stage, a non-distinct verifier, mock or
  provider-only output labeled as an executed target check, a workspace/target
  mismatch, and similar). It enforces nothing automatically: it runs only when
  someone invokes it, and CI runs only its tests on synthetic fixtures, never on
  real reports. A pass means a report is internally consistent, not that the
  stages ran. A check may record `result` (`pass`, `fail`, `error`); a completion
  claim with a failing check and triage not run is rejected. A check with no
  `result` is treated as unknown and creates no triage requirement.
- Author validation claims (#14): intake extracts them into the optional
  `validation_claims` ledger section, the Test Executor reproduces the low-cost ones
  with `tools/reproduce_claims.py` (links, tables, `git diff --check`), and the Adversarial
  Verifier inspects the evidence record and the revision it covers. The report keeps
  author-reported results, independently reproduced results and gaps apart. The checker
  (`claim-*` rules, see Testing Strategy) rejects author-only evidence, stale heads,
  count mismatches and a completion claim without `claims_extraction`. It cannot detect an
  omitted claim or invented evidence. The orchestration runtime does not run these
  tools, and authorization to run them is prose-only until #7.
- The host-invocation evaluation procedure and the deferred live capture
  experiment are tracked in #59. No live capture result is claimed.

Design history: `docs/design/issue-13-*.md`.
