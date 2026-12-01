# Issue 13: native-host activation and evidence proposal

Status: bounded design approved by the user on 2026-09-25; host-capture
capability milestone attempted; evaluator path stopped for missing required
capture evidence. Approval is not Issue 13 acceptance or closure.
See the [capture result](issue-13-capture-milestone.md) before resuming work.
Read with the [investigation](issue-13-investigation.md) and
[adversarial review](issue-13-review.md).

## Decision requested

Approve a bounded native-host mitigation and evaluation change. It strengthens
the installed QA Agent Team skill's activation/reporting contract and evaluates
actual host traces. It does not add a runtime router, change provider execution,
or claim universal prevention of host non-entry. If universal interception is
required, this design is insufficient and a separate host integration is needed.

The behavioral omission is verified; its deeper cause is unknown. This proposal
addresses the demonstrated observability/coverage gap. Its effect on activation
must be measured rather than described as a proven causal repair.

## Alternatives considered

| Alternative | Assessment |
| --- | --- |
| Add more runtime workflow stages | Existing stages already specify required work; cannot catch non-entry |
| Change CLI default from automate to qa | Changes unrelated behavior and still does not intercept native conversations |
| Add only instruction text | Useful mitigation but no evidence of improved activation or detection |
| Build full host/action adapter infrastructure | Broader than justified; supported interception is not established |
| Host contract plus captured-trace evaluation | Recommended bounded approach, with explicit enforcement limits |

## Supported surface and sequence

1. Use the installed qa-agent-team skill in a native host with available delegation
   and trace capture. Skill discovery wording must cover explicit natural-language
   team requests and explicit skill selection. Generic root instructions reinforce
   this only when loaded; external sessions must not depend on this root file.
   Clarify registry invocation metadata without pretending it drives host selection.
2. Before substantive review, read the skill, identify qa/automate mode, workspace,
   target repository and requested reference, then resolve base/head. Metadata reads
   needed to resolve a target are setup. Inaccessible references remain explicitly
   unresolved; never fabricate SHAs. Preserve active workflow intent across follow-ups.
3. Gather intake/Sources of Record and classify objective, human, blocked and unknown
   steps. Dispatch actual execution and a distinct adversarial verifier. Preserve
   their returned results and references to the artifacts/revisions examined.
4. Reconcile findings against evidence. Missing stages or unresolved contradictions
   produce incomplete coverage, not a substituted solo-review conclusion. Ordinary
   solo reviews remain supported when that is the requested workflow.
5. Report execution kind, actual roles/skills/checks, target revision, verifier
   disposition, limitations and human decisions. A report ready for sign-off is
   not a completed/accepted workflow. Triage is conditional. Knowledge closeout
   follows approved sign-off; rejection is not approval and must be reported as such.

## Evidence boundary and first milestone

Before writing the grader, capture a bounded synthetic host session and verify
the supported event format exposes the input, successful skill reads, delegation
identities, returned outputs, target binding and check execution/results. Inspect
the original captured events before defining normalization. Local Codex CLI
(version recorded privately) advertises `exec --json`; this establishes an output
option, not that all required agent events are present. The current conversation
shows delegation IDs, but no exported trace format has been validated here.

If essential events are unavailable, stop that implementation path, report the
capture limitation, and revise the design at the human gate. Do not invent event
fields or make an agent-written ledger stand in for host evidence. A documented
manual capture is acceptable only if its provenance and necessary events can be
inspected; otherwise host validation stays blocked.

The offline evaluator checks a supplied trace. It cannot intercept arbitrary
responses, force skill selection, authenticate an edited transcript, or prove
internal understanding of a skill. Hashes detect inconsistency, not authenticity.
Keep runner-captured raw evidence distinct from agent-authored assertions and
synthetic fixtures. Default to insufficient evidence for unsupported/truncated
formats, unresolvable references or unverifiable capture provenance.

## Evaluation contract

The evaluation case supplies expected invocation independently of the agent's
output. Empty/no-entry traces fail a positive invocation case. Capture session
and agent IDs; require a returned verifier output from an agent distinct from
the executor, tied to the same target and evidence. Labels alone are insufficient.
Stage order and target consistency must be checked, not merely event counts.

Separate instruction-following outcome, trace sufficiency, check outcome and
human decision. A truthful blocked report may pass its negative scenario's rubric
while the QA run remains blocked. A detected product failure can still represent
proper orchestration. A pending sign-off report does not require a premature
curator, while claimed post-approval completion does require closeout evidence.

Required scenarios:

- Explicit skill syntax, natural-language team request, contextual continuation.
- Two synthetic target repositories; documentation-only PR and workspace mismatch.
- External session with installed skill but no AI Quality Platform AGENTS.md.
- Missing skill/delegation/access, unresolved reference and changed target head.
- Empty trace, missing skill read, missing verifier output, reused executor identity.
- Mock/provider-only output substituted for target execution; conflicting findings.
- Unsupported or truncated event capture and mismatched evidence references.
- Ordinary review, quoted historical mention and negated team request controls.
- Pending sign-off, rejected sign-off, approved sign-off with/without closeout.

Deterministic fixture tests prove the grader, not host activation. Fresh-host
trials measure activation separately with recorded host/model/configuration,
case results and explicit unknowns. Retain baseline and candidate traces from
fresh sessions; do not close the issue on synthetic results alone. Define the
campaign before running it; report observed failures, not only an aggregate score.
No claim of universal reliability follows from a finite passing sample.

Mutation checks remove activation/verifier evidence, reuse identities or replace
tool results with mock claims. Each must fail for the expected reason, then pass
after restoration. Run applicable contract/unit checks after implementation.

## Files of Record and scope

Expected existing edits after approval: AGENTS.md; qa-agent-team SKILL.md and its
discovery description; orchestrator role if needed; narrowly clarify registry
invocation metadata; Agent System and Testing Strategy documentation/Wiki.

Expected new files: one bounded offline trace evaluator under tools, its unittest
module and synthetic fixtures, and a host-evaluation procedure/coverage document.
Exact normalized event fields depend on the first milestone. Reuse existing
artifact terminology, Python test conventions and failure classifications.

Runtime/provider defaults and execution paths remain outside this proposal.
Keep unrelated uncommitted changes intact; isolate eventual implementation in a
branch/worktree when necessary. Use temporary synthetic repositories and unique
capture directories, no real customer data and no original external PR rerun.

Issue 14 separately governs reproduction of author claims. This proposal records
what ran; it does not claim every author check was independently reproduced.

## Acceptance mapping

| Issue 13 requirement | Planned evidence |
| --- | --- |
| Activation before review | Captured skill-read/selection and target/setup ordering |
| Actual mandatory stages | Linked intake/executor/distinct-verifier dispatch and output |
| Missing prerequisites | Explicit blocked/incomplete reports in negative cases |
| Execution-kind separation | Rejection of mocks/reasoning as executed checks |
| Contradictory/missing evidence | Non-success evaluation with retained findings |
| Generic behavior | Two targets, external-root absence and negative controls |
| Truthful reporting | Roles, skills, revisions, check outcomes, verifier and human state |

Implementation completion requires these checks, live host evidence and human
review. The issue remains open at this design gate.
