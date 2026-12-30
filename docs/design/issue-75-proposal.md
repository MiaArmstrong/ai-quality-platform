# Issue 75: record the exact reviewer model on every review finding

Status: revised after the Verifier critique and the owner's design-gate decisions
(2026-12-30). No code written.
Base: origin/main 427ef83 (rebased; `MIN_TESTS` is 894 there). Branch `design/75-review-ledger-model`.

## Gate decisions (2026-12-30)

Recorded from the owner at the design gate. They override anything below that disagrees.

- D1, D3, D4, D6, D7, D8, D9: approved as originally recommended (line-position cut-over;
  additive v1 `effort` plus v2 overlay; `effort` token pattern; Codex `unknown` until a
  verifiable source exists; no backfill; mixed model is a warning, not a CI failure;
  `unknown` and `(not recorded)` are distinct labels).
- D2: the legacy-prefix digest is REQUIRED for the committed ledger, not optional. The
  original rationale ("net insertions are always caught without a digest") was wrong; see
  "Cut-over mechanism".
- D5/N2: a new finding's `model` must contain a version digit, or be the literal
  `unknown`. Only reviewers `codex` and `other` may record `unknown`.
  `adversarial_verifier` must record its exact id (for example `claude-opus-5-5`). Bare
  `claude-opus`, `codex` or `gpt` are rejected for new records.
- N1: a wrongly recorded model is permanent. No correction record type. Documented in
  Testing-Strategy; metrics show the wrong value as its own group.
- N3: the cut-over (70) and the legacy-prefix digest are bound to the committed ledger path
  `docs/metrics/review-findings.v1.jsonl` and apply automatically in every tool that
  validates it: `review_metrics`, `validate_ledger` default, `validate_contracts`, CI.
  Tests pass their own cut-over and digest explicitly. `main()` must be testable for the
  rule.
- Critique findings 2 (trailing newline), 4 (existing test changes), 7 (warning kinds):
  accepted, designed below. Findings 8 and 9 (nits) were my call: 8 adopted (group
  `other` by `reviewer_detail`), 9 documentation only.

## Re-check decisions (2026-12-30)

Recorded after the Verifier re-check (findings R1 to R6 and one nit). They override anything
above or below that disagrees.

Owner decisions:

- Effort: `effort` may be `unknown` for any reviewer, including `adversarial_verifier`. The
  exact level is recorded only when the orchestrator explicitly set it.
- Path hardening (R5): the cut-over and the digest rule apply whenever a ledger file's first
  70 lines hash to the pinned digest, whatever its path, in addition to the committed-path
  binding. Resolution order for `cutover=None`: committed path, else prefix-hash match, else
  `NO_CUTOVER`.

Orchestrator-accepted fixes:

- R1: `reviewers.other` stays pooled and the top-level JSON keys do not change. Only the
  `by_model` rows and the warnings for `other` are grouped by (`reviewer_detail`, model);
  the reviewer key `other:<reviewer_detail>` from the first draft is withdrawn.
  `test_reviewer_with_only_proposed_findings_reports_no_data` passes unchanged.
- R2: placeholder-safe model rule. ONE rule, applied to new records: a `model` token must (a)
  start with a letter, (b) contain at least one digit, and (c) have no `-`, `.`, `:`, `/` or
  `+` separated part that is a placeholder word once trailing digits are stripped. Placeholder
  words: `unknown null none na tbd todo default latest auto` (the design's list plus
  `unknown`; the whole-token forms `n/a` and `-` are rejected by the same check and by (a)).
  Stripping trailing digits is what rejects `unknown1`, `none0`, `unknown-2`, `tbd-1`,
  `latest-4`, `claude-opus-latest-1`; (a) rejects `0` and `1`. The only exception is the
  exact literal `unknown`, allowed for `codex` and `other` only. `effort` uses (a) and (c)
  without the digit rule, and the exact literal `unknown` is allowed for every reviewer.
- R3: a new `finding` with reviewer `other` must have a non-empty `reviewer_detail`.
- R4: Testing-Strategy states that reviewer `other` is never used for the adversarial
  verifier.
- R6: the `legacy_vs_new` NOTE reads "cannot be shown to be the same model; pooled precision
  may mix models" (it no longer says "not by itself a model change"). A series that contains
  `unknown` also carries a caveat line: model changes inside `unknown` cannot be detected.
- NIT: Testing-Strategy names the exact API model id as the canonical spelling (for example
  `claude-opus-5-5`, not `claude-opus-5.5`), so one model never splits into two groups.
- Implementation-review fixes: parts are also split on `_`, and a trailing `v?digits` suffix is
  stripped before the placeholder check, so `unknown_1`, `unknownv2`, `tbd_2` and `latest_4`
  fail. The real-ledger metrics test runs on lines 1 to 70 only, so a later legitimate model
  change cannot turn CI red (warnings never fail CI).
- Digest pin: the SHA-256 of ledger lines 1 to 70 (`str.splitlines()`, joined with `\n`) is
  `8f7d410bcef1009a666edc74889c44c8e797da0d21b7520d1d21e78394237019`, computed independently
  by the Verifier at b1d5bdb and 427ef83. The code constant must equal this literal, and a
  test asserts both that and equality with the hash computed from the committed ledger.

## Decision requested

Approve a rule that every NEW `finding` record in `docs/metrics/review-findings.v1.jsonl`
carries a non-null `model` and a non-null `effort` (each may be the explicit string
`unknown`), enforced by validation from a fixed cut-over point, and that
`tools/review_metrics.py` reports precision per reviewer AND model with a mixed-model
warning. Past records are not edited or backfilled.

## Facts (verified in this worktree, 2026-12-28)

- Ledger has 70 lines (re-checked on 427ef83: unchanged), all `finding` or `decision` records, newest `decided_at`
  2026-12-21T12:00:00Z. 16 `codex` findings: the `model` KEY IS ABSENT on all 16 (checked
  with `dict.get(key, default)`; the issue text says null, but the data has no key, and
  v1 allows both). 17 `adversarial_verifier` findings: `"model": "claude-opus"`, no version.
- `.agents/schemas/review-finding.v1.schema.json`: `finding.model` is
  `["string","null"]`, optional, `maxLength` 100; `finding` has
  `additionalProperties: false`, so an `effort` key is currently rejected.
- `tools/review_ledger.py` is read/validate only (`read_ledger`, `validate_ledger`,
  `effective_findings`). There is NO append tool; records are appended by hand or by an
  agent editing the file. Enforcement therefore has to be at validation time, which
  runs in CI through `tools/validate_contracts.py::_review_ledger_errors`.
- `tools/review_metrics.py::compute_metrics` groups by `reviewer` only.
- Date-times are checked by the explicit RFC 3339 helper `_valid_timestamp` in
  `review_ledger.py` (schema `format` is not enforced without an optional package).
  This is the #51 gap that was closed there.
- CI floor: `MIN_TESTS: "894"` in `.github/workflows/ci.yml` (main 427ef83); the PR must raise it.
- Docs that describe the ledger: `docs/wiki-staging/Testing-Strategy.md` (section
  "Review-finding ledger and reviewer metrics", lines ~126-225) and the docstrings in
  `tools/review_ledger.py` / `tools/review_metrics.py`. `docs/metrics/verifier-reports/pr-49.md`
  mentions the ledger only as provenance. No other doc describes it.

## Codex-model evidence (open question 1)

Checked read-only with `gh api` on merged PRs #71, #70, #63, #61 (issue comments,
review bodies, inline review comments), all authored by `chatgpt-codex-connector[bot]`.

| Surface | What it contains | Model/version/effort? |
| --- | --- | --- |
| Issue comment `<!-- codex-pull-request-review-summary -->` | status table, reviewed commit, trigger ("Manual request"), timestamp; hidden JSON `codex-review-state:v1` with `commit_sha`, `has_any_findings`, `has_unresolved_findings`, `status` for `code_review` and `security_review` | NONE |
| Issue comment / review body `<!-- codex-review-receipt:v1 -->` | outcome sentence, `Reviewed commit`, boilerplate about Codex in GitHub | NONE |
| Inline review comments (`pulls/<n>/comments`) | P-badge, title, body; API keys are standard GitHub fields plus Copilot-review fields | NONE |

- FACT: none of the four PRs exposes a model name, version or effort anywhere in the bot's
  comments, reviews or hidden state markers. A case-insensitive scan for
  model/gpt/effort/version found only the substring in the `chatgpt.com` link.
- FACT: only these four PRs were inspected, not all 11 PRs the ledger covers.
- INFERENCE: the GitHub Codex reviewer's model cannot be read from GitHub artifacts at
  all, so a Codex finding can be recorded only as `unknown` unless a human supplies it
  from a source outside the PR (for example Codex cloud settings, which this design did
  not inspect).
- UNKNOWN: whether the GitHub reviewer's model changed on or after Dec 15, 2026 (the
  issue's report of the Codex default-model change is unconfirmed from the repo's own
  evidence). The existing 16 Codex rows predate or straddle that date and stay `null`.
- UNKNOWN: whether any Codex-side setting (a settings page or a `@codex review`
  option) exposes the model. Not checked; do not assume.

Consequence: for Codex, "not knowable" is the normal case, so the explicit `unknown`
value is load-bearing, not an edge case. It must be a first-class, validated value.

## Requirements guarded

| ID | Requirement | AC |
| --- | --- | --- |
| R1 | A finding recorded after the cut-over without a usable `model` fails validation (null, missing, empty, blank, placeholder, wrong case, wrong type). | 1 |
| R2 | Same for `effort`. | 1 (issue scope: model, and effort where known) |
| R3 | A new record cannot opt out of R1/R2 by self-declaring itself old (no field, flag or timestamp the record controls decides "new"). | 1 |
| R4 | Past records (`null`, absent, bare `claude-opus`) still validate, unchanged. | scope: no backfill |
| R1b | A new finding's model must carry a version digit or be `unknown`; `unknown` only for `codex`/`other`; `adversarial_verifier` must record its exact id. | 1 (owner D5/N2) |
| R5 | Metrics group findings by reviewer and model with numerator/denominator; two models under one reviewer give two rows and a mixed-model warning. | 2 |
| R6 | The rule and the "unknown vs not recorded" distinction are written down in `Testing-Strategy.md`. | 3 |
| R7 | Existing semantics unchanged: append-only, PROPOSED decision never overrides CONFIRMED, only CONFIRMED counts. | regression |

## Chosen rule

1. New `finding` records must have `model` and `effort`, both non-null strings matching a
   strict token pattern (below). `unknown` is the one allowed "not knowable" value for both.
2. "Not recorded" means the key is missing or null. That is valid only for legacy lines.
   "Not knowable" means the literal `unknown`. The two are never conflated.
3. "New" is decided by line position, not by anything in the record (see cut-over).
4. Metrics label legacy missing/null as `(not recorded)`, distinct from `unknown`.

### Token rules (model and effort)

Shape: `^[a-z0-9][a-z0-9._:/+-]{0,99}$`, and not one of `null none n/a na tbd todo default
latest auto -`. The authoritative check in `review_ledger.py` is `re.fullmatch` on the
value (same approach as `_valid_timestamp`), because jsonschema applies `pattern` with
`re.search` and `$` also matches before a trailing newline (critique finding 2, reproduced
by the Verifier: `"unknown\n"` passed). The schema keeps the pattern for documentation and
for non-Python consumers; the Python `fullmatch` pass is what rejects `"x\n"` and `"x "`.
Empty string, whitespace, uppercase (`Unknown`), leading space, trailing newline and `None`
all fail, so the sentinel has exactly one spelling and group keys cannot split on case or
padding. `latest`/`default`/`auto` are rejected as aliases.

Additional rules for `model` only (owner D5/N2):

- Must contain at least one digit `[0-9]`, or be exactly `unknown`. Rejects `claude-opus`,
  `codex`, `gpt`; accepts `claude-opus-5-5`, `gpt-5.2-codex`.
- `unknown` is allowed only when `reviewer` is `codex` or `other`. For
  `adversarial_verifier` it is rejected: the Verifier's exact model id is knowable (the
  subagent is told it) and must be recorded.
- Expressed in the v2 overlay with `anyOf` (`const unknown` | digit-bearing token) plus
  `if reviewer == adversarial_verifier then model != unknown`.

`effort`: token shape only, no digit rule; `unknown` allowed for every reviewer. Documented
values: `low medium high xhigh max unknown`. Closed enum was declined (D4).

N1: a typo in a new `model` is permanent (append-only, and decision records cannot carry
`model`, which is also why a decision cannot re-attribute a finding). No correction record
type. Metrics show the wrong value as its own group and, if versioned, a `mixed_model`
warning; the Testing-Strategy section says so.

## Alternatives considered

| Alternative | Why rejected |
| --- | --- |
| Convention only (document it, no validation) | AC 1 requires failure or report; a convention is exactly the "rule passes when the field is dropped" shape. |
| New `schema_version` / `rules_version` field on each record | Self-declared: an old-style record could claim `v1` to dodge the rule. Also forces a field on every record. |
| Cut-over by `decided_at >= T` | Self-declared and back-datable; a new record with `decided_at` 2026-12-01 would dodge the rule. Would also need the explicit timestamp helper to be trusted for security rather than shape. Appending a decision with an old timestamp for a legacy finding is legitimate, so timestamps cannot separate "new". |
| A `cutover` marker record inside the ledger | Self-declared and droppable: deleting or never appending the marker disables the rule. |
| Rename ledger to `review-findings.v2.jsonl` and copy history | Rewrites/duplicates history, churns every doc and CI path, breaks the append-only provenance; large diff. |
| Make v1 `model` required globally | Fails the 33 legacy findings; forbids "no backfill". |
| Report-only (metrics warns, validation passes) | Allows silent drift until someone reads the report. Metrics warning is still added (R5), but as a second layer. |
| Per-reviewer rule (Codex exempt because unknowable) | Reintroduces null; `unknown` already expresses unknowable with a tripwire that the field was considered. |

## Cut-over mechanism

Position-based, bound to the committed ledger path (N3). `LEGACY_LINES = 70` (the ledger
length on b1d5bdb and 427ef83). Every `finding` record on 1-based raw line number greater
than 70 must also pass the v2 overlay; lines 1-70 are checked against v1 only.

Why position alone is NOT enough (correction of the first draft, critique finding 1,
demonstrated by the Verifier's simulation): the last finding is on line 33 and lines 34-70
are all `decision` records, which the overlay accepts trivially. Inserting up to 37
model-less findings anywhere in the prefix only pushes decisions past line 70, and no
error results. My earlier claim that inserted lines always shift a legacy finding across
the boundary was false for this ledger.

Therefore the SHA-256 digest of the first 70 lines is REQUIRED (D2): digest of the lines
as returned by `str.splitlines()`, joined with `\n` (line-ending neutral; the first 70
lines contain no blank lines, no BOM and only LF; the digest begins `8f7d410bcef1`, the
full value is computed and pinned at implementation time and cross-checked against the
Verifier's `sim.py` value). Any insertion, deletion, edit or reorder inside lines 1-70
gives "legacy prefix modified", and a file with fewer than 70 lines fails the same way
(truncation). Changing a legacy line deliberately requires editing the constant, which is
visible in review. After line 70 the append-only rule is enforced by the overlay for
findings and unchanged for decisions and escaped defects.

Binding to the path:

- `Cutover(lines: int, prefix_sha256: str | None)`; `REPO_CUTOVER = Cutover(70, <digest>)`;
  `NO_CUTOVER` (every line legacy, no digest).
- `read_ledger(path, schema=None, *, cutover=None)` and
  `validate_ledger(path, schema=None, *, cutover=None)`: when `cutover is None`, the
  default is `REPO_CUTOVER` if `path.resolve() == DEFAULT_LEDGER.resolve()`, else
  `NO_CUTOVER`. So `review_metrics` on the default path, `validate_ledger(DEFAULT_LEDGER)`
  and CI cannot skip the rule by default. `--ledger OTHER` is a different file with no
  committed history to protect and gets no rule (documented; this also removes the
  arbitrary-boundary problem of critique finding 6).
- `validate_contracts._review_ledger_errors(root)` passes `REPO_CUTOVER` explicitly because
  it validates `root / docs/metrics/review-findings.v1.jsonl`, the committed ledger path
  relative to `root` (including copies of the tree in tests).
- Test seam: `review_metrics.main(argv=None, *, cutover=None)` forwards `cutover` to
  `read_ledger`, so `main()` can be driven against a small temp ledger with
  `Cutover(0, None)` or with a digest, making the rule reachable end to end (critique
  finding 6). No CLI flag is added, so an operator cannot weaken the rule.
- Existing synthetic-ledger tests use temp paths, so they get `NO_CUTOVER` and keep passing
  (one exception, below).

Timestamps are not used, so there is no date-time format dependency; `decided_at` is still
checked by `_valid_timestamp`. `decision` and `escaped_defect` records after line 70 are
unaffected (R7). Line numbers are `str.splitlines()` numbers, which also split on U+2028,
U+0085 and form feed that JSON allows unescaped in strings; this can differ from what git
and editors count. It is pre-existing, consistent with the digest, and noted in the
`review_ledger` docstring (nit 9, documentation only).

## Schema and tooling changes

Schema versioning decision: additive v1 edit plus a small v2 overlay, not a full v2 copy.

- `.agents/schemas/review-finding.v1.schema.json`: add optional `effort` (same shape as
  `model`: `["string","null"]`, maxLength 100) to `finding` so legacy-compatible tooling
  can carry it; `model` unchanged. No legacy record changes validity.
- NEW `.agents/schemas/review-finding.v2.schema.json` (~45 lines): overlay applied only to
  records after the cut-over. `if record_type == finding then required [model, effort]`
  with both `type: string`, token `pattern`, `not enum placeholders`; `model` additionally
  `anyOf` [`const unknown`, digit-bearing token] and, for `adversarial_verifier`, not `unknown`. Does not
  repeat v1 `$defs`; the record must pass BOTH v1 and v2 (two validators, same record).
  `record_type` other than `finding` passes the overlay trivially. Because it is not
  `additionalProperties: false` itself, v1 still governs unknown keys.
- `tools/review_ledger.py` (+~75): `Cutover`, `REPO_CUTOVER`, `NO_CUTOVER`, `LEGACY_LINES`,
  path-bound default, load the overlay schema, validate records on line > cutover.lines
  against it, `re.fullmatch` token check, required prefix digest check (read once before
  the loop; error names line 1), updated module docstring. Use `jsonschema` already imported; no hand-rolled
  parsing. Errors keep the `file:line: field: message` format.
- `tools/review_metrics.py` (+~85): group effective findings by `(reviewer, model_label)`,
  where `model_label` = the `model` string, or `(not recorded)` for null/absent; for
  reviewer `other` the reviewer key is `other:<reviewer_detail>` (nit 8: different tools
  must not pool); `main(argv=None, *, cutover=None)` seam. Add
  `by_model` under each reviewer in JSON, a text table, and `warnings`.
- `tools/validate_contracts.py` (+~8): pass `REPO_CUTOVER` and check the overlay schema is
  present (same style as existing "missing schema" error).
- `.github/workflows/ci.yml` (1 value): raise `MIN_TESTS` from 894 to the measured count.

## Effort-level handling

Field `effort` on `finding` records. Required for new findings (R2), token pattern, `unknown`
when not knowable (Codex GitHub reviewer today: no surface exposes it). Legacy lines have no
`effort`; metrics label them `(not recorded)` and do not treat them as `unknown`. Metrics
groups by model only (AC 2); within a group, if more than one distinct effort label occurs,
add a separate "mixed effort" warning (no precision split). Rationale: the issue ties the
Claude /code-review behavior change to effort, so a silent effort change is the same
contamination, but splitting rows by effort would make tables sparse.

## Metrics output format

Per reviewer, existing pooled lines stay unchanged, followed by a by-model table.

Label classes (used only for warnings): VERSIONED (digit-bearing token), UNKNOWN
(`unknown`), LEGACY (`(not recorded)`, or a recorded string with no digit such as the 17
existing `claude-opus` rows). History with bare names therefore never produces a "two
models" alarm by itself. Numbers below are illustrative.

```
Reviewer: adversarial_verifier
  by model:
    model              findings  confirmed  precision
    claude-opus        17        17         14/17 (82.4%)
    claude-opus-5-5     4         3          3/3 (100.0%)
  NOTE [legacy_vs_new]: reviewer 'adversarial_verifier' has 17 findings with an unversioned
  or unrecorded model alongside 4 with a versioned model. Expected one-time cut-over; not
  by itself a model change.
Reviewer: codex
    (not recorded)     16        16         12/15 (80.0%)
    unknown             3         2          1/2 (50.0%)
  NOTE [legacy_vs_new]: 16 findings unrecorded and 3 unknown; they cannot be shown to be
  the same model.
After a real change:
    claude-opus-5-5     4         3          3/3 (100.0%)
    claude-opus-5-6     2         2          1/2 (50.0%)
  WARNING [mixed_model]: reviewer 'adversarial_verifier' spans 2 distinct versioned models:
  claude-opus-5-5, claude-opus-5-6. Pooled precision is not comparable; use the per-model rows.
  WARNING [mixed_effort]: reviewer 'X' model 'Y' spans 2 recorded effort levels: high, max.
```

Warning kinds (critique finding 7), JSON `warnings: []` always present:

- `mixed_model` (WARNING): two or more distinct VERSIONED models for one reviewer series.
  The real-change alarm and the AC 2 warning.
- `legacy_vs_new` (NOTE): the series has a LEGACY and/or UNKNOWN label together with any
  other label. Informational, expected once, states how many findings are unattributed.
  Never says "mixed models", so it neither masks nor mimics a real change; if a real change
  also exists both appear.
- `mixed_effort` (WARNING): two or more distinct recorded efforts (`unknown` and
  `(not recorded)` excluded) within one reviewer+model group; no extra precision rows.

Each row prints `numerator/denominator (pct)` via `format_ratio`; zero denominator prints
`no data`. Rows reuse the existing per-reviewer computation factored over a finding subset.
Order: sorted by label, `(not recorded)` first. A single-label series prints one row and no
note. Exit code stays 0 for every warning kind. Warnings appear even for series with only
unconfirmed findings. A wrongly recorded versioned model (N1) shows as its own row and
triggers `mixed_model`.

## Test plan

All in `tests/test_review_metrics.py` (new classes) unless noted; temp ledgers via the
existing `LedgerFile`/`finding()` helpers. New-rule tests pass `cutover=Cutover(0, None)`
(everything is new) or an explicit `Cutover(n, digest)`. Rough count 18 to 20 test methods
(several are subTest sweeps). `MIN_TESTS` is raised from 894 to the measured total at
implementation time.

Validation (AC 1, R1-R4):

1. Valid new finding passes: `claude-opus-5-5`/`high` for the verifier, `unknown`/`unknown`
   for `codex` and `other`.
2. Sweep over `model` `[missing, None, "", " ", "  x", "x ", "x\n", "unknown\n", "Unknown",
   "UNKNOWN", "null", "none", "n/a", "latest", 123, ["x"], "x"*101]`: each fails with an
   error naming the line and `model`. Same sweep for `effort` (with `"unknown\n"`,
   `"high\n"`). Assert at least one error AND that it mentions the field.
3. D5/N2: `claude-opus`, `codex`, `gpt` rejected for every reviewer; `claude-opus-5-5` and
   `gpt-5.2-codex` accepted; `unknown` accepted for `codex` and `other`, rejected for
   `adversarial_verifier`.
4. Position cut-over: N legacy lines (null/missing/bare `claude-opus`) then one compliant
   and one non-compliant finding; with `Cutover(N, None)` only the line after N fails.
5. Digest (required): fixture whose legacy tail is DECISION records (findings first, then
   decisions, as in the real ledger). Insert 1, 2 and 3 model-less findings inside the
   prefix: with `Cutover(N, None)` assert zero errors (documents why position alone is
   insufficient); with `Cutover(N, digest)` each case yields "legacy prefix modified".
   Also edit one legacy line, delete one, reorder two, truncate below N lines: all error;
   unmodified passes; CRLF and LF copies give identical results.
6. Self-declared old: a new record with an old `decided_at`, or an extra
   `schema_version`/`legacy` key, still fails.
7. Decision and `escaped_defect` records after the boundary need no model; PROPOSED
   decision after CONFIRMED still does not override (existing decision tests unchanged).
8. Real ledger: `validate_ledger(DEFAULT_LEDGER)` with no cutover argument has no errors,
   the file has at least `LEGACY_LINES` lines, and the resolved default for
   `DEFAULT_LEDGER` is `REPO_CUTOVER`; for a temp path it is `NO_CUTOVER`.
9. Legacy `null`/absent model and bare `claude-opus` remain valid under the default for a
   temp path, and on lines 1-70 of the real ledger.
10. `main()` end to end: `review_metrics.main([..., "--ledger", tmp], cutover=Cutover(0, None))`
    exits 1 for a new finding without a model (stderr names the line) and 0 for a valid
    one; with `Cutover(n, digest)` and a modified prefix it exits 1.

Metrics (AC 2, R5):

11. Two versioned models under one reviewer (3 valid + 1 invalid on A; 1 valid + 2 invalid
    on B): exactly two `by_model` rows with correct numerators/denominators, pooled numbers
    unchanged, exactly one `mixed_model` warning in JSON and in the text output.
12. One model: one row, no warning. Legacy `claude-opus` + `claude-opus-5-5`: two rows, a
    `legacy_vs_new` note and NO `mixed_model`. Codex `(not recorded)` + `unknown`: distinct
    rows, `legacy_vs_new` only.
13. Two versioned models plus legacy rows: `mixed_model` AND `legacy_vs_new` both present.
14. Mixed effort in one model: `mixed_effort`, no extra row; `unknown` effort does not
    trigger it.
15. Zero-denominator row prints `no data`; PROPOSED-only rows do not count; warnings still
    shown. `other` findings with different `reviewer_detail` do not pool.

### Existing tests that change (critique finding 4)

`test_repository_validation_includes_ledger` (line ~391) writes a 1-line ledger into a copy
of the tree and asserts exactly one "review ledger" error containing `:1`. With the
required digest in `validate_contracts`, that tree also yields a "legacy prefix modified"
error naming line 1, so the count becomes 2 and the `:1` assertion no longer isolates the
`MAYBE` error. Rework: assert the `MAYBE` outcome error and the digest error separately by
content, and add a second case where an exact copy of the real ledger plus one compliant
appended finding validates clean. Implementation also greps `DEFAULT_LEDGER` and
`review-findings.v1.jsonl` in `tests/` for other tests that copy the real ledger. The first
draft's claim that existing tests are untouched is withdrawn. All other existing tests use
temp paths (`NO_CUTOVER`) and should pass unmodified; to be confirmed by running the suite.

### Mutation-verification plan (AGENTS.md section 8)

| Test | Regression to reintroduce temporarily | Expected failure |
| --- | --- | --- |
| 2 (model sweep) | Drop `model` from overlay `required`, or make it nullable | null/missing/empty accepted, sweep fails |
| 2 (effort) | Remove `effort` from overlay `required` | effort sweep fails |
| 2 (newline) | Replace `re.fullmatch` by `re.search`/`re.match`, or drop the `$` anchor | `"x\n"`, `"unknown\n"`, `"x "` accepted, sweep fails |
| 3 | Remove the digit requirement; or allow `unknown` for `adversarial_verifier` | `claude-opus`/`gpt` accepted; verifier `unknown` accepted |
| 4 | Change boundary `>` to `>=` or off by one | wrong line flagged or missed |
| 5 | Skip the digest check, or hash fewer lines | inserted/edited/deleted/truncated prefix accepted |
| 6 | Skip the overlay when `decided_at` is old or a `legacy` key is present | self-declared-old test fails |
| 8 | Default `cutover` to `NO_CUTOVER` for the committed path | default-resolution assertion fails |
| 10 | Make `main` ignore its `cutover` argument | end-to-end exit-code test fails |
| 11 | Group by `reviewer` only (old aggregation) | row-count and warning assertions fail |
| 11, 13 | Emit `mixed_model` only for `len(models) > 2` | warning assertion fails |
| 12 | Count LEGACY labels as distinct versioned models | spurious `mixed_model` fails |
| 14 | Include effort in the group key | two rows instead of one |
| 15 | Pool `other` regardless of `reviewer_detail` | pooled-row assertion fails |
| 7 | Let a PROPOSED decision override CONFIRMED | existing decision tests fail |

Each mutation is run once; the failing test and reason go in the PR body; then reverted.

## Configuration paths

- Behavior-changing: the cut-over constants (`LEGACY_LINES`, required digest); which
  schema set is applied (v1 only vs v1 + v2); the `cutover` argument default versus
  `REPO_CUTOVER` in `validate_contracts`.
- Setup-only: the path to the ledger (`--ledger`).
- Path binding: the rule and digest follow the committed ledger path (resolved), and
  `validate_contracts` for `root`-relative copies. `--ledger OTHER` gets no cut-over rule by
  design; tests cover the default resolution (test 8) and the `main()` seam (test 10).
- No shared configuration is mutated by tests (temp files only), so no restore needed.

## Docs to update (AC 3, AGENTS.md section 15)

- `docs/wiki-staging/Testing-Strategy.md`: in "Review-finding ledger", change "model if
  known" to the rule: new findings (line > 70) require `model` and `effort`, `unknown` is
  the explicit not-knowable value (not allowed for the Verifier, whose model must carry a
  version digit), null/missing means "not recorded" and is legacy-only;
  how to find the model per reviewer (Verifier: the agent's configured model id; Codex
  GitHub reviewer: not exposed by receipts or status comments as of 2026-12-28, so
  `unknown`); that metrics report per reviewer and model with a mixed-model warning; no
  backfill, past values stay as recorded. Add the cut-over and digest-update procedure and the N1 statement: a wrong model is
  permanent and shows as its own group; there is no correction record.
  About 30 to 40 lines.
- Docstrings in `tools/review_ledger.py` and `tools/review_metrics.py`.
- `knowledge/mempalace/` (working memory): add or update one short entry pointing to the
  Wiki section and recording the Codex-evidence finding with its date and limits. Check
  for an existing entry first.
- Not needed: README, AGENTS.md.

## Files expected to change

| File | Change | Lines (approx) |
| --- | --- | --- |
| `.agents/schemas/review-finding.v1.schema.json` | optional `effort` | +6 |
| `.agents/schemas/review-finding.v2.schema.json` | new overlay | +45 |
| `tools/review_ledger.py` | cutover, path binding, overlay, fullmatch, digest | +75 |
| `tools/review_metrics.py` | by-model grouping, warning kinds, main seam | +85 |
| `tools/validate_contracts.py` | pass `REPO_CUTOVER`, schema presence | +8 |
| `tests/test_review_metrics.py` | new classes, one reworked test | +300 |
| `docs/wiki-staging/Testing-Strategy.md` | rule, N1, format | +45 |
| `.github/workflows/ci.yml` | `MIN_TESTS` 894 to measured | 1 |
| `knowledge/mempalace/<entry>.md` | pointer | +10 |

Total about 575 lines, under the ~800 soft limit. Implementation can ship as one PR.

## Files of Record

- `.agents/schemas/review-finding.v1.schema.json`
- `tools/review_ledger.py`, `tools/review_metrics.py`, `tools/validate_contracts.py`
  (`_review_ledger_errors`, lines ~397-413)
- Verifier critique and simulation scripts (scratch, not committed)
- `tests/test_review_metrics.py` (incl. `test_repository_validation_includes_ledger`; helpers `finding`, `LedgerFile`, `metrics_for`; fixture
  `tests/fixtures/review_findings_synthetic.v1.jsonl`, 16 lines)
- `docs/metrics/review-findings.v1.jsonl` (70 lines at design time; must not be edited)
- `docs/wiki-staging/Testing-Strategy.md` (section "Review-finding ledger and reviewer metrics")
- `.github/workflows/ci.yml` (`MIN_TESTS`)
- `AGENTS.md` sections 3, 6, 8, 15

## Risks and residual uncertainty

- Position boundary assumes append-only growth. It is on raw `splitlines()` line numbers; the
  digest covers the first 70. A legitimate prefix rewrite needs an explicit constant change.
- A Codex model identified by a human from outside GitHub is self-asserted in the
  ledger; this design makes it explicit but not verified. The ledger cannot tell a true
  model id from a mistyped one.
- `unknown` can become a dumping ground. The metrics warning and the per-model `unknown`
  row make its volume visible.
- Not checked: Codex cloud settings, PRs other than #71, #70, #63, #61.

## Decisions: status after the design gate

D1 to D9 are settled (see "Gate decisions (2026-12-30)"). D2 became required; D5 became
"version digit or `unknown`, and `unknown` only for `codex`/`other`". N1 (wrong model is
permanent, documented), N2 (who may use `unknown`) and N3 (cut-over and digest bound to the
committed ledger path) are settled.

Left to the Architect, for the owner to veto: nit 8 adopted (group `other` by
`reviewer_detail`); nit 9 documentation only; `effort` may be `unknown` for every reviewer
(the owner scoped the stricter rule to model); `legacy_vs_new` is a NOTE and, like all
warnings, does not change the exit code.
