# Issue 13: revised evidence design adversarial review

Reviewer: delegated revised_capture_review, distinct from the primary.
Date: 2026-09-25. Design: [evidence revision](issue-13-evidence-revision.md).

Verdict: SUPPORTED_WITH_CONCERNS for the conditional app-server design;
INSUFFICIENT_EVIDENCE to resume evaluator implementation or resolve Issue 13.

The reviewer independently inspected repository instructions and original design,
generated installed protocol definitions, unsuccessful sandbox RPC captures and
successful user-profile parent/child history. No files changed or model probes
were run by the reviewer.

Confirmed evidence: actual child start/completion identity in parent history,
matching child ancestry, child command output/exit 0, child final response, parent
skill-read command and input message.

| Concern | Disposition |
| --- | --- |
| Return receipt unproven: empty wait fields and null delivery | Keep gate; completion/narrative cannot substitute for payload delivery |
| Exact dispatch instructions absent | Require actual assignment/handoff capture before role and target grading |
| Ambient gitInfo is not external base/head | Require explicit target revision evidence in next probe |
| Full history may omit unpersisted actions | Validate pagination and reconcile live/final history; gaps remain insufficient |
| Parent filter absent from default generated schema | Resolved by experimental schema; pin capability and binary/protocol versions |
| Sandbox reads used another home/socket | Treat as environment-limited, not evidence of absent child history |

Recommendation: use app-server readback as a partially validated candidate,
retaining the stop condition until handoff, return linkage, completeness and
target binding are demonstrated. A narrower interpretation of return evidence
would require explicit design approval. Fresh-host activation evaluation remains
separate from retrospective history recovery.

The primary incorporated these concerns in the proposal. No evaluator schema,
grader, runtime/provider change or issue closure was performed.
