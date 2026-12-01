# Issue 13: host capture capability result

Date: 2026-09-25. Status: INSUFFICIENT_EVIDENCE; evaluator implementation path
stopped under the approved design gate. Issue 13 remains unresolved.

## Actual probes

Used the installed Codex CLI (version recorded privately), `exec --json`, a read-only sandbox,
and a synthetic local Markdown file. The runner saved the exact input separately
as `prompt.txt`. The input explicitly requested a skill read followed by exactly
one native child that reads the file and checks its first line. This tests capture
capability, not unprompted activation, full QA execution or PR acceptance.

Raw outputs remain in a local, git-ignored runtime artifact area:

| Capture | Configuration and observed outcome |
| --- | --- |
| issue-13-capture-01 | Ephemeral; network blocked before execution; interrupted after retries |
| issue-13-capture-02 | Ephemeral with network access; skill read succeeded; delegation failed with no thread ID; host exited 0 |
| issue-13-capture-03 | Normal persistence with network access; skill read succeeded; host exited 0; parent narrative claimed a child completed |

Each directory contains prompt.txt, sample.md, host.jsonl and host.stderr.txt.
No raw host output is committed. Host exit zero is not a passing evidence result.

## Inspection of the completed persistent capture

The supported stdout stream contains a thread ID, turn events, parent messages,
and a completed skill-read command with output and exit code 0. It also contains
two wait calls, each with an empty receiver_thread_ids list and empty
agents_states. There is no structured child spawn, child command, or returned
child result. The parent's final narrative names `/root/capture_probe` and says
the check passed, but that is an agent assertion, not the required tool evidence.

| Required evidence | Observed support |
| --- | --- |
| Input | Runner-preserved prompt; not a user-input event in stdout |
| Skill read | Successful parent command with captured file contents |
| Actual child identity/dispatch | Missing from structured stdout |
| Child command and result | Missing; asserted only in parent final text |
| Child return linked to dispatch | Missing; wait receiver/state fields empty |
| Repository base/head binding | Not exercised by this file-only probe |

This is a capture limitation for the tested CLI/configuration, not proof that
delegation never occurred or that every host has the same limitation. Normal
persistence avoided the observed ephemeral error, but still did not provide the
required evidence. No hidden session data or fabricated normalized records were
used to fill the gaps.

## Review and disposition

The primary inspected all three raw traces and parsed their actual event types.
A distinct capture_verifier agent was dispatched, but failed with a usage-limit
error before returning a review. Independent adversarial verification is therefore
incomplete; no positive verifier verdict is claimed.

No evaluator schema, grader, synthetic trace fixtures, activation mitigation,
runtime/provider changes or Issue 14 work was implemented. The approved design
requires stopping this path when essential capture evidence is unavailable.

Return to design review: identify and validate a supported capture/export that
exposes actual child dispatch, commands and linked returns. Any proposed additional
capture source needs its provenance and completeness reviewed before adoption.
Until then, retain the stopped state. Fresh-host activation evaluation and final
sign-off remain outstanding; these forced capability probes do not satisfy them.

## Subsequent supported-source investigation

The [revised evidence design](issue-13-evidence-revision.md) records successful
app-server history recovery of actual child execution from this same probe.
This does not change the stdout limitation above. Exact handoff and return-delivery
evidence remain unresolved; evaluator implementation is still stopped.
