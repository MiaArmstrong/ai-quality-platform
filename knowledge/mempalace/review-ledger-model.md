# Review ledger records the reviewer model (issue #75)

**Status:** working

**Last reviewed:** 2026-12-30

## Observation

New findings in `docs/metrics/review-findings.v1.jsonl` (line 71 onward) must carry an exact
`model` and an `effort` (`unknown` allowed where not knowable). The 70 legacy lines are
pinned by a SHA-256 in `tools/review_ledger.py`. The Codex GitHub reviewer's comments,
review bodies and status comments show no model, version or effort (PRs #71, #70, #63, #61,
read 2026-12-28; the other PRs and Codex cloud settings were not checked), so Codex
findings are `unknown` unless a human supplies the model from outside the PR.

## Source / evidence

Issue #75; `docs/design/issue-75-proposal.md`; `tools/review_ledger.py`;
`tests/test_review_model_ledger.py`.

## Confidence

medium (Codex evidence covers four PRs only)

## Implications

Do not hand-append a finding without `model` and `effort`; validation fails. Do not edit
lines 1-70 without updating the pinned digest in the same change. Whether the Codex
reviewer's model changed after Codex's default-model change reported in the issue is
unconfirmed.

## Canonical documentation

docs/wiki-staging/Testing-Strategy.md, section "Model and effort (issue #75)"
