# Issue 13: revised evidence-source design

Status: proposed evidence-source revision, not evaluator implementation approval
or Issue 13 acceptance. Date: 2026-09-25.
Adversarial review: [SUPPORTED_WITH_CONCERNS](issue-13-evidence-revision-review.md);
required capture gaps remain unresolved.

## Investigation outcome

The documented app-server history API recovers evidence absent from `exec --json`.
Using the user profile that created capture-03, `thread/read` with includeTurns
returned parent history. It includes subAgentActivity started and completed items
whose agentThreadId identifies the same child. Reading that child returned its
actual commandExecution, output, exitCode 0 and final agentMessage. Its source
metadata identifies the expected parent_thread_id. This establishes actual child
execution; it is stronger than the parent's narrative.

The initial standalone server used the sandbox's separate profile and could not
find the parent. The sandbox proxy could not connect to its control socket.
These are environment/access observations, not evidence that the owning host
lacks thread history. Correct-profile readback succeeded without resuming a
thread or starting a model turn.

The installed CLI generated protocol definitions with and without experimental
fields. The experimental output includes parentThreadId filtering; the default
output omits it. These are vendor protocol definitions, not an evaluator schema.
One directly linked child was returned with nextCursor null; its actual source
parent was checked. Future capture should prefer IDs in parent activity records
and avoid broad history discovery.

Raw evidence is ignored and local (not committed):

- a local runtime artifact: generated protocol definitions, default and experimental
- a local runtime artifact: unsuccessful sandbox reads (app server and proxy)
- a local runtime artifact: successful request/response log and the parent
  and child history readbacks

Parent and child session IDs: (session IDs recorded privately).
No unrelated sessions were deliberately selected, no hidden database was parsed,
and no model execution or evaluator implementation occurred in this investigation.

## Candidate sources

| Source | Status and appropriate use |
| --- | --- |
| exec --json | Retain as live parent evidence; observed incomplete for child execution |
| App-server thread/read | Documented read-only history; observed parent-child activity and actual child commands |
| App-server paginated history | Version-dependent/experimental; candidate for complete history, not yet exercised here |
| App-server live item notifications | Candidate for receipt timing and linkage; not demonstrated in this investigation |
| Raw session files/SQLite | Not adopted; private implementation storage is not a supported evidence contract |
| Agent-written ledger or parent summary | Claims only; cannot replace tool records |

Official [app-server documentation](https://learn.chatgpt.com/docs/app-server)
describes non-resuming history reads, pagination and experimental descendant
filters. The installed binary's generated definitions establish its field names.
Schema presence alone does not establish actual emission or completeness.

## Revised design

Use a version-pinned host evidence bundle assembled through app-server reads and,
where demonstrated necessary, live notifications. Preserve original request and
response bytes, explicit host/profile/transport identity, CLI version, protocol
definition hashes, runner input and target repository/base/head. A source hash
detects inconsistency, not authenticity. Protect and minimize local raw data;
publish only sanitized summaries, never credentials or unrelated session history.

1. Capture the expected invocation independently of the agent's output. Resolve
   the owning host/profile before reading the known parent ID. Record failures
   as failures, not empty successful histories.
2. Read parent items and discover children only through actual parent activity
   IDs or supported parent-filtered queries corroborated by child metadata.
   Preserve item, turn and thread IDs. Do not equate role names with identities.
3. Read each linked child's commands, final output and terminal state. Command
   text, cwd, output, exit status and target binding are required for check claims.
   Null/missing output or exit status is not a pass.
4. For paginated stores, use full item views, explicit ordering and exhaust
   cursors. Detect repeated cursors, missing pages and unsupported operations.
   Reconcile live/history discrepancies rather than assuming snapshots are lossless.
5. Preserve separate evidence for dispatch, child execution, child completion,
   return delivery to parent and parent reconciliation. A completed child or
   last-known agentsStates value alone is not proof of result delivery.

## Remaining gate: return delivery

Observed subAgentActivity completion links the child to the parent, but contains
no result payload or child final-item reference. Parent wait items still have
empty receiver/state fields. The parent's matching prose must not fill this gap.
Thus actual child execution is now supported, while delivery of the specific
child result to the parent remains INSUFFICIENT_EVIDENCE.

Exact delegated handoff content is also not established: the parent activity
item has no task prompt, and the recovered child contains no userMessage with
that assignment. A child command does not by itself establish the intended role,
acceptance criteria or artifact handoff. Ambient gitInfo is not evidence of an
external target's base/head. The next capture must demonstrate both assignment
content and explicit target binding as well as return delivery.

Before adopting an evaluator schema, a bounded supported live/history capture
must show an actual return/message item linking child identity and result to the
parent, or an independently documented equivalent with observable semantics.
If unavailable, keep this path stopped. Do not weaken return delivery into child
completion without a separate explicit design decision changing the requirement.

The next proposed capability experiment uses a synthetic repository and one child,
captures app-server item notifications plus post-run parent/child history, and
tests the exact linkage above. It must pin repository revisions, which the earlier
file-only probe did not exercise. No universal interception, runtime/provider
change, Issue 14 work or original external PR acceptance is included.

## Validation and acceptance boundaries

The existing probe supplied deliberate skill/delegation instructions; recovered
history does not establish fresh-host activation reliability. Keep activation
mitigation, activation detection and capture completeness separate. Original
positive/negative invocation cases, distinct verifier identity, human gates and
post-approval knowledge closeout remain required by the approved proposal.

No grader or synthetic trace fixtures may substitute for real capture. Only after
the evidence gate passes should an evaluator schema be designed. Its offline
tests and fresh-host activation trials remain separate deliverables.
