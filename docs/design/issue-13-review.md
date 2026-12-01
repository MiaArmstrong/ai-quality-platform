# Issue 13: adversarial design review

Status: design critique, not implementation acceptance.
Reviewer: delegated `design_verifier` agent, distinct from Architect and primary.
Standard: [Adversarial Verification](../../.agents/standards/adversarial-verification.md).

Verdict: SUPPORTED_WITH_CONCERNS for the bounded mitigation/evaluation design;
INSUFFICIENT_EVIDENCE to claim Issue 13 resolved.

## Findings and disposition

| Finding | Disposition in revised proposal |
| --- | --- |
| Runtime guard cannot prevent a host from never entering it | No runtime-only fix; host limitation explicit |
| Root AGENTS change does not reach external sessions | Installed skill discovery surface and root-absent external evaluation required |
| Agent ledger can invent dispatch/evidence | Inspect captured host events with linked identities/results; ledger alone rejected |
| Normalized event format may not exist in actual host output | Capture capability milestone before grader implementation; revise if unavailable |
| Empty/no-entry case can be skipped by using agent-selected expected workflow | Expected invocation belongs to evaluation case, not agent output |
| Role labels can masquerade as independent verification | Distinct actual agent identity and returned result bound to evidence required |
| Synthetic passing fixtures do not prove host activation | Separate fresh-host evaluation required before closure |
| Mandatory curator before sign-off conflicts with stage ordering | Pending-human and post-approval completion evaluated separately |
| New protocol might be misreported as verified historical root cause | Deeper cause remains unknown; mitigation requires measured evaluation |

Quoted historical mentions, negated requests and ordinary reviews must remain
negative controls. Unsupported/truncated traces are insufficient, never green.
Two synthetic targets must work without repository-name branches.

## Residual concerns and gate

At initial design review the capture milestone was unperformed. The subsequent
[capture probes](issue-13-capture-milestone.md) did not expose required child
evidence in the supported stdout stream; the evaluator path is stopped.
A transcript hash cannot authenticate a
transcript, and repository code cannot stop arbitrary host prose from bypassing
the evaluator. These limits are part of the proposed scope, not deferred evidence
that can silently be waived.

The primary accepted these design refinements. The Architect's initial proposal
and verifier critique are preserved separately from the investigation; no agent
review replaces the required human design approval.

The user approved the bounded design on 2026-09-25, explicitly preserving the
capture prerequisite and requiring a return to design review if essential host
evidence is unavailable. This approval does not accept or close Issue 13.
