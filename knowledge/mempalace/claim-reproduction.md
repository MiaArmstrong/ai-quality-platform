# Author validation claim reproduction

**Status:** working  
**Last reviewed:** 2026-12-16

Author claims ("42 links checked", "table structure checked", "`git diff --check`
passes") are extracted at intake, reproduced by the Test Executor with
`tools/reproduce_claims.py` and challenged by the Adversarial Verifier. The report
checker (`tools/check_qa_team_report.py`, `claim-*` rules) rejects author-only
evidence, a stale head, a mismatched count and a completion claim with no
`claims_extraction`.

Limits worth remembering: the checker cannot see an omitted claim or an invented
evidence record, the orchestration runtime does not run the tools, and authorization
to run them is prose-only until issue #7. Evidence records go in a referenced
artifact or a `text` fence, never a second `json` fence.

Provenance: [Issue 14](https://github.com/MiaArmstrong/ai-quality-platform/issues/14),
its approved design and the independent verifier rounds. Canonical pointers:
[Testing Strategy](https://github.com/MiaArmstrong/ai-quality-platform/wiki/Testing-Strategy)
and [Agent System](https://github.com/MiaArmstrong/ai-quality-platform/wiki/Agent-System)
(staged copies in `docs/wiki-staging/` until republished).
