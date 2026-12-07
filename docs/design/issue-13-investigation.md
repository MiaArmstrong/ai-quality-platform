# Issue 13: workflow activation investigation

Status: investigation complete; design and implementation approval pending.
Work item: [Issue 13](https://github.com/MiaArmstrong/ai-quality-platform/issues/13).
Date: 2026-09-25.

## Evidence and classification

Primary classification: ORCHESTRATION. Confidence: HIGH for the omitted workflow.
Reproducibility: NOT RETRIED. The original external-project QA was not rerun.
The behavior is verified by the primary agent's admission in the conversation:

> This was a **single-agent documentation review**, not an execution of the QA Agent Team workflow.

The user reports an explicit team invocation. The visible original review turn
contains a PR handoff, rather than that literal invocation. No complete original
host trace or runtime run ID is available. This limits causal attribution; it
does not negate the observed omission of skills and delegated review.

The first failure was workflow non-entry. No skill read, intake handoff, executor
dispatch, separate verifier or knowledge closeout occurred. A solo document
comparison followed. Initial network restrictions were overcome for retrieval;
they do not account for skipping a locally available skill or delegation.

## Mechanism and alternatives tested against source

The existing skill already instructs the orchestrator to delegate. The QA graph
already includes intake, execution, verification, conditional triage, sign-off
and knowledge closeout. Missing workflow instructions are not the demonstrated
cause. The lighter-path provision does not authorize silent solo substitution.

Repository runtime controls apply after explicit entry. The CLI constructs a
mock executor; the engine defaults to `automate`. Context compilation loads
skills for an already selected role. None of these paths intercepts native host
conversations before skill selection. A guard inside this runtime cannot catch
a conversation that never invokes it. Mock/provider reasoning also cannot stand
in for external-project execution.

The registry calls qa-agent-team `orchestrated` and `standalone: false`. No
executable invocation selector consuming those fields was found. This is a
metadata ambiguity to clarify, not a verified explanation of the incident.

Deeper root-cause status: UNKNOWN. Host selection failure is observed, but model
internals, context loss, discovery problems and a specific metadata cause are
not established. The generic coverage gap is established: existing runtime tests
enter the workflow explicitly, so they do not evaluate host non-entry.

## Sources of Record

| Source | What it establishes |
| --- | --- |
| [Root contract](../../AGENTS.md) | Evidence, design gate and knowledge requirements |
| [QA skill](../../.agents/skills/qa-agent-team/SKILL.md) | Delegation and required stage responsibilities |
| [QA graph](../../.agents/workflows/qa.workflow.json) | Declared QA stage order |
| [CLI](../../orchestration/cli.py) | Mock entrypoint; no conversational selector |
| [Runtime](../../orchestration/runtime.py) | Explicit engine/run entry and internal transitions |
| [Context compiler](../../orchestration/context.py) | Skill loading after role selection |
| [Registry](../../.agents/agent-registry.yaml) | Descriptive invocation metadata and role wiring |
| [Runtime tests](../../tests/test_multi_role_workflow.py) | Explicit workflow entry, not host activation |
| [Provider tests](../../tests/test_provider_adapter.py) | Explicit role context compilation |
| [Runtime documentation](../../orchestration/README.md) | No real action/test adapters |
| [Working memory](../../knowledge/mempalace/provider-adapter.md) | Mock/provider boundary history |

Inspected baseline: HEAD `95bd790567930af4b7904f94ff7bafcfac6a47e0`, with existing
uncommitted provider/routing work. That work was preserved. Source observations
about modified files describe the working tree, not an asserted merged state.

Canonical [Agent System](https://github.com/MiaArmstrong/ai-quality-platform/wiki/Agent-System),
[Architecture](https://github.com/MiaArmstrong/ai-quality-platform/wiki/Architecture)
and [Testing Strategy](https://github.com/MiaArmstrong/ai-quality-platform/wiki/Testing-Strategy)
were retrieved. Their Architect-only execution description lags the committed
multi-role demo (observed 2026-09-25; `docs/wiki-staging/` has since been updated,
but the live Wiki still carried this wording as of 2026-12-07). Current source takes precedence; synchronization belongs in the
eventual fix. This drift is not proven to have caused host non-entry.

Official [skill documentation](https://learn.chatgpt.com/docs/build-skills)
describes explicit selection and description-based activation. Official
[skill evaluation guidance](https://developers.openai.com/blog/eval-skills)
recommends observing host tool events across explicit, contextual and negative
cases. These sources inform evaluation design, not a guarantee of host interception.

## Validation performed

The primary agent ran:

```text
python -m unittest discover -s tests -p test_multi_role_workflow.py -v
Ran 18 tests in 3.513s
OK
```

This supports current runtime regression behavior only. It neither reproduces
the original incident nor proves host activation works. No fix, mutation test,
fresh-session invocation evaluation or external PR QA was performed.

## Investigation participants and unresolved evidence

Primary agent: source/issue/Wiki gathering, official documentation and baseline
test execution. Delegated root-cause analyst: independent read-only inspection
using failure-triage. Architect: source-based design alternatives. Adversarial
verifier: critique of the proposed design before the human gate.

All agents share the host model family; this is not independent human judgment.
Original model settings, skill-discovery snapshot, full invocation trace and
latency/cost remain unknown. The supported host trace format and available
delegation evidence must be established before claiming live trace coverage.
