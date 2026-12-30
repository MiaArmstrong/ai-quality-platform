# Testing Strategy

## Contract validation

`tools/validate_contracts.py` checks registry and workflow schemas, referenced
files, role/skill/standard dependencies, capabilities, tiers, verdict enums,
required gates, artifact I/O declarations, outcome transitions, and duplicate
IDs or transitions.

## Offline tests

Deterministic mocks test workflow transitions, authorization, gates, persistence,
routing, provider adaptation, canonical and semantic validation, repair,
redaction, and crash recovery without provider network calls. The merged
multi-role provider workflow remains a regression baseline.

The offline `qa-three-tier-demo` infrastructure adds a controlled three-case
pilot dataset with independent gold rubrics, seeded arm ordering, blinded
verifier context, versioned `qa_intake/v2` evidence references, and persistent
campaign call reservations. It is a demonstration dataset, not a statistically
meaningful benchmark. Real provider evaluation runs only behind the guards
described on the Provider Execution page, which records its execution and
recovery history; no controlled-comparison result is claimed.

### Critical-coverage scoring (`coverage_method` v2)

`evaluate_qa_intake` scores critical coverage against the hidden gold rubric
(independent of provider output). A gold scenario is covered when a test-plan
item cites the scenario's `(artifact_type, pointer)` evidence reference **and**
its casefolded `description + " " + expected_result` contains every required
assertion. The free-form `test_area` label is not used (issue #40: it is not
constrained by the contract, so exact-label matching penalised correct plans
for wording alone).

- Alphabetic assertions match as casefolded substrings. Digit-only assertions
  match on digit boundaries (`(?<!\d)1(?!\d)`), so `1` does not match `100`.
  Residual: prose such as "1 through 100" still credits `page-size-min`, and
  digit runs adjacent to letters, signs or decimal points still match (`1`
  matches `-1`, `1.5`, `page1`, `v1.0`, `1e5`; `0` matches `0x10`). Assertions
  mixing digits with other characters (`1.5`, `-1`) are plain substrings, so
  `1.5` matches `11.5`.
- Items with identical normalised evidence refs and whitespace-collapsed text
  collapse to the first before matching. The collapse is exact-match only:
  items differing by even one token are not collapsed, and there is no
  refs-per-item cap (owner decision).
- Scoring is a deterministic maximum bipartite matching (Kuhn's augmenting
  paths; items by index, scenarios in rubric order): one item credits at most
  one scenario, and covered scenarios are the matched ones. A single
  parameterised test that spans several scenarios therefore under-counts (for
  example one `1, 100, INVALID_PAGE_SIZE` item credits one of three).
- Each evaluation records `coverage_matches` (scenario to `item_index`,
  `test_id`, `test_area`) for audit; it is not scored, and the model-derived
  fields are bounded and redacted like the other evaluation lists.

What this measures: a separate item cites the gold evidence and restates the
assertion. It does not prove the test is a good test. Many assertions appear
verbatim in provider-visible inputs, and padding or restating text can satisfy
them; negation is not detected ("does not return DIVIDE_BY_ZERO" still
matches). The adversarial Verifier, not this metric, is the quality check.
Provider-visible identifiers can also equal gold IDs (for example the
requirement ids `divide-zero` and `json-export`), so blinding of gold IDs is
partial; the score never depends on them.

Rejected alternatives: (2) normalised or alias matching of `test_area` (ongoing
maintenance); (3) giving both arms an area-ID vocabulary (weakens blinding);
(4) human or LLM-judge adjudication (cost, and a judge enters the evidence
chain; human spot audit remains optional via `coverage_matches`).

`coverage_method` is mandatory on every evaluation (`evidence-assertion-one-to-one/v2`).
An evaluation without the key was scored by v1 (exact `test_area == scenario_id`
plus evidence and assertions). A resumed campaign can contain both; never
compare coverage numbers across methods.

## Continuous integration

The `offline-validation` job (`.github/workflows/ci.yml`) runs on pull requests
and pushes to `main` on Ubuntu with Python 3.13, `contents: read`, no secrets,
and only `requirements-dev.txt` installed. Steps: contract validation,
a forbidden-tracked-paths guard (`tools/check_forbidden_paths.py`: fails if
`git ls-files` includes `.portfolio-review/` at any depth or `.env`-style files
other than `.env.example`/`.env.template`; the guard's pattern list lives only in that
script; matching is case-insensitive), `compileall -q orchestration tools tests`, `tools/run_offline_tests.py`, and a
separate verification step.

The test helper performs unittest discovery and prints one
`TEST SUMMARY` line (ran, executed, skipped, expected failures, unexpected
successes, failed, errored) plus each skip reason. `executed = ran - skipped -
expected_failures`. It fails on any failure or error, or when executed tests are
below `MIN_TESTS`, so all-skipped or expected-failure-only runs cannot pass. It
writes a results file only after a completed run; the verification step fails if
the file is missing, unsuccessful, or below the floor, which catches a test
process that exits early. Skips are reported but do not fail the job.

`MIN_TESTS` is a floor defined once in the job `env` of `ci.yml`; raise it to the
new `executed=` value when tests are added or removed. Real-provider tests stay
opt-in and never run in CI. Marking the job as a required check in the "Protect
main" ruleset is an owner action. Mutation verification on GitHub-hosted runners
is recorded in the introducing pull request once those runs exist.

## Provider smoke testing

Optional OpenAI demonstrations are disabled by default. The Architect smoke path
and the controlled `qa-provider-demo` paths send no tools, perform no outward
actions, and validate their declared artifacts. The multi-role demonstrations
cover both bounded ambiguity escalation and successful progression through
Requirements Analyst, deterministic QA Intake, and Adversarial Verifier to a
pending human `qa_signoff` gate. Provider usage, latency, attempts, repair,
routing, artifact validation, and bounded sanitized results are recorded.

## Test design

`.agents/standards/test-design.md` governs how test plans are built:

- risk-based P1/P2/P3 tiers scored by impact x likelihood
- derivation techniques: equivalence classes, boundary values, state
  transitions, decision tables, authorization matrix, configuration paths,
  error guessing, and AI-behavior partitions
- placement at the cheapest reliable layer
- an explicit list of what not to add as durable automation (whether a step is
  executed by an agent or a human is decided by intake step 9)

Known product defects are pinned with characterization tests, not generic
expected-failure markers. QA Intake applies the standard when it builds a test
plan, and the Adversarial Verifier uses it to judge whether a plan is adequate.

## Adversarial verification

Verification attempts to prove a result wrong: it looks for vacuous tests,
unobserved authoritative state, bypassable authorization, stale evidence,
unsafe recovery, and discrepancies between telemetry and persisted state.
The standard catalogues specific vacuous-green patterns, including the
default-state trap (the expected end state already held before the action),
assertions on inputs or stubs, one-shot reads after async actions, and coverage
measured by tag count rather than by tests that can fail.

PR #1's adversarial review found multiple trust-boundary defects despite a green
suite. Negative tests and runtime fixes were added before merge. Green tests are
necessary evidence, not proof that the intended guarantees cannot be bypassed.

## Failure classification

Failures are classified as `PRODUCT`, `TEST`, `ORCHESTRATION`, `ENVIRONMENT`, or
`UNKNOWN`. Insufficient evidence must not be converted into a product defect just
to produce a conclusion.

## Review-finding ledger and reviewer metrics

Whether a reviewer's findings were real is recorded in an append-only ledger,
`docs/metrics/review-findings.v1.jsonl` (one JSON record per line, schema
`.agents/schemas/review-finding.v1.schema.json`). Three record kinds:

- `finding`: PR number and head SHA, reviewer (`adversarial_verifier`, `codex`,
  `other` with a `reviewer_detail`), `model` and `effort` (see "Model and effort"
  below), review round, link to
  the finding, the reviewer's severity copied verbatim, an outcome
  (`VALID_FIXED`, `VALID_DEFERRED` with `deferred_issue`, `INVALID`, `DUPLICATE`
  with `duplicate_of`, `UNKNOWN`), `outcome_status`, and who decided it and when.
- `decision`: appended later to set a finding's outcome (`finding_ref`, `outcome`,
  `outcome_status`, `decided_by`, `decided_at`, optional `summary`, plus
  `deferred_issue` / `duplicate_of` when the outcome requires them). The ledger is
  strictly append-only: a PROPOSED finding becomes CONFIRMED by appending a
  decision, never by editing the earlier line. A finding may also be written
  CONFIRMED directly when a human records it in the first place. A decision's
  `finding_ref` must match a finding on an earlier line; `finding_ref` is unique
  across `finding` records only. `duplicate_of` may not point at the record itself,
  and effective duplicate links may not form a cycle.

  Effective outcome (what the metrics use): if the finding has a confirmed outcome
  (written CONFIRMED, or set by a CONFIRMED decision), the latest CONFIRMED one
  counts, and later PROPOSED decisions are pending only. Otherwise the latest
  decision counts, or the finding's own outcome if there are no decisions. A
  PROPOSED decision after a confirmed outcome is valid but does not change the
  metrics; the report lists it as a pending proposal until a later CONFIRMED
  decision settles it. Reason: agents propose, humans decide (AGENTS.md section
  5); a proposal must never undo a human-confirmed judgment. "Latest" is decided by
  line order in the file, not by `decided_at`.
- `escaped_defect`: a defect found after merge, with `introduced_by_pr` (null when
  the introducing PR cannot be shown) and a short evidence string.

Entries hold links and short distilled summaries only (no secrets, private
content or personal data).

Governance: an agent may propose an outcome (`outcome_status` `PROPOSED`); only a human-`CONFIRMED` outcome
counts toward metrics. An agent grading another agent of the same model family is
the correlated judgment described in AGENTS.md section 5.

`python tools/review_metrics.py [--ledger PATH] [--json]` prints, per reviewer:

- Only `CONFIRMED` findings are counted; `PROPOSED` ones are listed separately as
  unconfirmed.
- precision = (`VALID_FIXED` + `VALID_DEFERRED`) / (`VALID_FIXED` +
  `VALID_DEFERRED` + `INVALID`). `UNKNOWN` and `DUPLICATE` are excluded from the
  denominator and reported separately; `UNKNOWN` is never valid or invalid.
- duplicate share and unknown share are over confirmed findings; confirmed
  findings are also counted per review round, and escaped defects are counted.
- Every percentage is printed with numerator/denominator; a zero denominator
  prints `no data`, never 0% or 100%. An empty ledger reports no data (exit 0).

`tools/validate_contracts.py` validates the ledger in the CI "Validate contracts"
step. `deferred_issue` is allowed only with `VALID_DEFERRED` and `duplicate_of` only
with `DUPLICATE`; `decided_by` / `recorded_by` need a non-blank character;
`decided_at` / `recorded_at` are checked explicitly as RFC 3339 date-times (uppercase `T`, seconds
required, offset `Z`, `z` or `±HH:MM`; leap seconds are not accepted). `--json` output carries a top-level `no_data` flag (true when no
confirmed finding exists). It rejects invalid JSON lines, a missing or unknown outcome, a missing
`deferred_issue` or `duplicate_of`, and a repeated `finding_ref`, naming the line.

### Model and effort (issue #75)

Per-reviewer precision is only meaningful if the reviewer's model is known, so every NEW
`finding` records `model` and `effort`. "New" means a ledger line after line 70 (the
length when the rule was adopted); it is decided by line position, never by a field of the
record, so a record cannot declare itself old.

- `model`: the exact API model id, spelled as the provider spells it (`claude-opus-5-5`,
  not `claude-opus-5.5` and not `Claude Opus 5.5`), so one model is never split into two
  groups. Required token: lowercase letters, digits and `. _ : / + -`, starting with a
  letter, containing a version digit, with no placeholder word (`unknown`, `null`, `none`,
  `na`, `tbd`, `todo`, `default`, `latest`, `auto`; parts are split on `- . _ : / +` and a
  trailing `v`-and-digits suffix is ignored, so `unknown1`, `unknownv2`, `tbd_2` and
  `latest-4` fail; `gpt-5-nano` and `claude-opus-5-5` pass). Bare `claude-opus`, `codex` or `gpt` are rejected.
- The exact literal `unknown` means "not knowable". For `model` only `codex` and `other`
  may use it; `adversarial_verifier` must record its exact model id (the subagent knows
  it). The Codex GitHub reviewer exposes no model in its receipts, status comments or
  inline comments (checked on PRs #71, #70, #63 and #61, 2026-12-28), so its findings
  are `unknown` unless a human supplies the model from a source outside the PR.
- `effort`: the level the orchestrator explicitly set (`low`, `medium`, `high`, `xhigh`,
  `max`), or `unknown`, which is allowed for every reviewer. Do not guess it.
- `other` is never used for the adversarial verifier: that would bypass the exact-model
  rule. A new `other` finding must carry a non-blank `reviewer_detail` naming the tool.
- Missing or `null` model means "not recorded" and is valid only on the legacy lines
  (the 16 Codex findings have no model). Metrics label it `(not recorded)`, which is
  different from `unknown`. The 17 legacy Verifier findings say `claude-opus`, a recorded
  name without a version: metrics show them as their own `claude-opus` row, not as
  `(not recorded)`. There is no backfill; past values stay as recorded.
- A wrongly recorded model is permanent: the ledger is append-only and a `decision`
  cannot change a finding's model. It shows up as its own `by model` row, and as a
  `mixed_model` warning if it looks like a version. There is no correction record.

Guard on the legacy lines: the SHA-256 of lines 1 to 70 is pinned in
`tools/review_ledger.py` (`LEGACY_PREFIX_SHA256`). Inserting, editing, deleting,
reordering or truncating anything in those lines is a `legacy prefix modified` error,
because the last legacy findings are followed only by decision records and position
alone would miss an insertion. The rule and the digest apply to the committed ledger path,
in CI (`tools/validate_contracts.py`) and in `tools/review_metrics.py`, and to any file
whose first 70 lines hash to the pinned digest, whatever its path. A different file
(`--ledger OTHER`) gets no cut-over rule. To change a legacy line on purpose, edit
the constant in the same reviewed change.

`tools/review_metrics.py` prints a `by model` table under each reviewer (confirmed
count and precision per model, with numerator/denominator) and a `warnings` list in
`--json`. `other` keeps its single pooled row; only its rows and warnings are split by
`reviewer_detail`. Warnings never change the exit code:

- `WARNING [mixed_model]`: a reviewer series has two or more distinct versioned models.
  Pooled precision is not comparable; use the per-model rows.
- `WARNING [mixed_effort]`: one model has two or more recorded effort levels (`unknown`
  and `(not recorded)` are ignored).
- `NOTE [legacy_vs_new]`: `(not recorded)`, an unversioned name or `unknown` appears with
  other labels. Those findings cannot be shown to be the same model, so pooled precision
  may mix models.
- `NOTE [unknown_model]`: a series containing `unknown` cannot reveal a model change
  inside `unknown`, so a real change there is invisible.

Assumptions (conservative, owner may change): the same point raised again in a
later round is its own `finding` record, marked `DUPLICATE` with `duplicate_of`
pointing at the earlier `finding_ref` (which must appear on an earlier line);
`finding_ref` is unique per finding; "total findings" includes unconfirmed ones.

Backfill (issue #45): the ledger was seeded with two complete review sets, all
`PROPOSED` by `claude-orchestrator`. The owner then confirmed every proposed outcome
unchanged (including the #39 same-tier repair finding staying deferred to #41),
through appended `CONFIRMED` `decision` records. A documentation-only finding (the
PR description being out of date) counts toward precision like any other. The two
findings deferred to #38 and #40 were later proposed `VALID_FIXED` when those issues
were fixed (PRs #53 and #56); the owner confirmed both on 2026-12-21.

- Included: all 16 Codex inline findings on PRs #36, #39 and #49 (outcomes proposed
  from thread state, replies, fixing commits and follow-up issues #38, #40, #41),
  and the 17 adversarial-verifier findings on PR #49, distilled in
  `docs/metrics/verifier-reports/pr-49.md` (the original reports were never
  published). `review_round` and `pr_head_sha` use the commit the Codex comment was
  originally made on (`original_commit_id`), because GitHub's `commit_id` moves as
  the PR grows.
- Excluded: verifier findings on other PRs (never recorded publicly); #37 (FU-1 to
  FU-9), which is only the deferred subset of the #36 verifier pass and would bias
  verifier precision upward; escaped defects (no clear evidence of a merged PR
  introducing a defect found after merge, so none were added).
- Caveats: the two reviewers' precision figures cover different scopes (Codex
  over #36, #39 and #49; the verifier over #49 only) and should not be compared
  with each other. The verifier findings come from the orchestrator's unpublished
  notes, which kept the defects raised. Side observations the verifier made that
  were not defect claims, such as r1-f6's note that a `review_round` of 1.0 is
  valid, were not recorded as separate findings. If any were actually claims, the
  verifier's precision is overstated. Verifier r1-f1 and the Codex finding on the
  same commit (no way to confirm a PROPOSED finding) were raised independently,
  so they are recorded as separate findings, not as duplicates.
- A point that repeats a finding from before the ledger can still be recorded as its
  own finding with the earlier one mentioned in its `summary`.

Open decisions: whether external review tools (for example CodeRabbit) share this
schema. Recall measurement is tracked separately in #46.

## QA Agent Team report checker

`tools/check_qa_team_report.py` checks a QA Agent Team report's stage ledger
offline and deterministically (no model calls). It extracts exactly one fenced
`json` block (or reads a bare `.json` ledger), validates it against
`.agents/schemas/qa-team-report-ledger.v1.schema.json`, then applies cross-field
honesty rules and lists every violated rule by stable id. Exit codes: 0 pass,
1 reject, 2 unreadable input. Warnings (base equal to head, completion with no
target-executed check, text after the ledger) are reported separately and never reject.

A pass means the report is internally consistent. It does not prove any stage ran.
The checker enforces nothing unless someone runs it. CI runs only its tests
(`tests/test_check_qa_team_report.py`) against synthetic fixtures in
`tests/fixtures/qa_team_reports/`, one failing fixture per rule; it does not check
real reports. Every rule was mutation-verified (AGENTS.md section 8) by disabling
it and confirming its own fixture test fails. "Execute reported a failure" is
defined from the optional check `result` (`fail` or `error`, added to the ledger
schema in the same change); a check with no `result` is unknown and creates no
triage requirement. Also documented behaviour: revisions compare by prefix,
repository names compare exactly (case-sensitive), agent ids compare after
`strip()` and `casefold()`, duplicate JSON keys are rejected, and a ledger hidden
only inside an HTML comment is not detected.

## Claim ledger and report checker rules (issue #14)

The stage ledger takes two optional, additive sections: `claims_extraction` (intake
records whether it looked for author validation claims: `extracted`, `none_found` with
the sources examined, or `not_assessed` with a reason) and `validation_claims` (one
entry per claim with scope, expected result, claimed count, reproduction method and
provenance, a disposition of `REPRODUCED`, `FAILED`, `BLOCKED`, `UNKNOWN` or `EXCLUDED`,
evidence mapped from the tool's record, and the verifier's assessment). The schema
checks shape and required-when conditions only; every value rule is a named checker
rule, so each fires after the schema passes:

| Area | Rule ids |
| --- | --- |
| Independence | `claim-reproduced-author-only`, `claim-evidence-nontarget-kind` (mock or provider-only), `claim-author-script-executed`, `claim-reproduced-not-attempted` |
| Binding | `claim-evidence-agent-mismatch`, `claim-evidence-repo-mismatch`, `claim-evidence-base-mismatch`, `claim-evidence-stale-head` (any disposition: an old-head run belongs in `stale_evidence` under UNKNOWN), `claim-stale-evidence-not-unknown`, `claim-evidence-wrong-check` (scope kind must match the subcommand) |
| Result | `claim-reproduced-exit-nonzero`, `claim-reproduced-empty-population`, `claim-reproduced-has-defects`, `claim-failed-evidence-inconsistent`, `claim-failed-without-triage`, `claim-failure-relabelled` (independent evidence at the current head with defects, from any tool, must be FAILED), `claim-failed-refuted-not-listed` (under completion a FAILED claim the verifier REFUTED must be listed), `claim-exit-disposition-mismatch` |
| Evidence shape | `claim-evidence-record-incomplete` and `claim-evidence-tool-unrecognized` (evidence naming `tools/reproduce_claims.py` with one of its three subcommands exactly must carry every mapped field; a missing, misspelled or reworded tool name cannot skip them), `claim-unsupported-count-contradiction` |
| Counts and limits | `claim-count-mismatch` (compared per category, including a category the run did not observe; a `count_note` downgrades it to the warning `claim-count-differs-noted`), `claim-equivalent-scope-undisclosed`, `claim-limits-undisclosed`, `claim-limits-plain-supported` |
| Extraction | `claim-extraction-missing` (a `team_qa` completion claim needs `extracted` or `none_found`), `claim-extraction-inconsistent`, `claim-id-duplicate` |
| Verifier | `claim-verifier-assessment-missing`, `claim-verifier-agent-mismatch`, `claim-verifier-not-distinct`, `claim-verifier-revision-mismatch`, `claim-reproduced-refuted-completion` |
| Gaps | `claim-gap-not-listed` (each `BLOCKED`, `UNKNOWN` or `EXCLUDED` claim id must appear as a whole token in `outstanding_human_decisions` under a completion claim; `C1` does not match `C10`) |

The exit-status meanings (0 clean, 1 defects, 2 prerequisite, 3 empty) apply to `tools/reproduce_claims.py` only: any integer exit status can be recorded for another tool (REPRODUCED needs a recorded 0, FAILED non-zero), and a manual inspection needs no tool fields, but both still need an independent run in the target repository at its revisions, a non-empty population and an observed result. `reproduction.limits` is a structured list (`unsupported_items`, `narrowed_scope`, `attribute_overrides`, `items_not_validated`, `manual_inspection`): the checker derives the limits from the evidence, requires each to be listed and forbids a plain SUPPORTED verdict when any applies. `differences` is free text for the reader and is not read (a bounded equivalent must have it). Claim ids need a digit; `reason`, `count_note`, `record_ref` and `sources_examined` need a letter or digit.

`single-agent-has-team-fields` also rejects a verifier assessment or extracting stage on
a single-agent review. Warnings: `claims-none-found`, `claim-count-differs-noted`, `claim-count-not-recorded` (a number in the claim text with no `claimed_population`), `claim-reproduced-refuted-open` (REFUTED verdict in an incomplete report); a
REPRODUCED or FAILED claim with independent evidence counts as a target check for
`completion-without-checks`. Evidence records go in the artifact named by
`record_ref` or a `text` fence; a second `json` fence is rejected as
`ledger-block-multiple`.

`command_provenance` is self-declared (the checker cannot tell a `repo_tool` from a script the PR added), and another tool's evidence is not matched against the claim's scope kind. What the checker cannot detect: contradictory free text (claim text, observed result, notes and differences are not read), look-alike agent ids (compared after `strip()` and `casefold()` only), a run of our tool recorded under another tool name (it skips the record-field and scope-kind checks, but defects it shows still make the claim FAILED), a claim intake omitted (`none_found` cannot be told
from a missed claim), and whether an evidence record is real. It does not open
`record_ref`, recompute `record_sha256` or know the tool ran, so internally consistent
invented evidence passes (re-reading saved evidence is a deferred follow-up). The
orchestration runtime does not run these tools; the host agent does. Authorization to
run them is prose-only until issue #7. Tests: `tests/test_check_qa_team_report.py` (one
failing fixture per rule), `tests/test_check_claim_ledger.py` (schema shape, rule edges,
fixture migration guard) and `tests/test_claim_ledger_end_to_end.py` (a real tool run in a
synthetic repository mapped into a claim and accepted, then author-only evidence, an
omitted run, a stale head, an altered count and other tampering rejected). Existing
team completion fixtures were migrated to carry `claims_extraction`.

## Claim reproduction tools

`tools/reproduce_claims.py` re-runs, offline and read-only, the low-cost checks an
author most often claims in a documentation PR: Markdown links (`md-links`), GFM
table structure (`md-tables`) and `git diff --check` for the PR range (`diff-check`).
A reviewer can run it instead of repeating the author's claim. `diff-check` uses the
Python standard library and the git binary only; `md-links` and `md-tables` also need
`markdown-it-py` (`requirements-dev.txt`, CommonMark plus GFM tables) and exit 2 with
`markdown_parser_missing` when it is not installed. The tool never adds the
checked repository to the import path, and the parser version is recorded in
`tool_versions`. Python can still import from the repository when started with
`PYTHONPATH=.` or an empty `PYTHONPATH` element, or with `-m` from inside the
checkout, so run it as `python -I tools/reproduce_claims.py ... --repo <checkout>`
from a trusted copy of the tool. A whole run has no time budget: each file is bounded,
but many large hostile files can add up to minutes. Commands use fixed argument lists, no shell. The tool
itself writes nothing and makes no network connection; git is resolved to an
absolute path outside the repository, replacement objects, lazy fetching and network
protocols are disabled, and partial clones are refused (exit 2, `partial_clone`).
It reads git objects at `--head` and does not read the working tree, so a clean
checkout cannot make a PR's whitespace look clean. It needs `--repository` (a label
such as `owner/name`, never a path), `--base` and `--head`; git 2.40 or newer is
required for `diff-check` (`git --attr-source`).

Each run prints one evidence record (`--json`), `claim-check-evidence/v1`, shaped by
`.agents/schemas/claim-check-evidence.v1.schema.json`. It carries the full base,
head and merge-base SHAs, tool and git versions, the checked population (unit,
count, files, per-category counts), the changed-file subset, the run configuration,
findings, unsupported items, exit status and a `record_sha256` digest of its own
canonical JSON. `observed_result` states the scope (including any `--paths`
narrowing and globs that matched nothing), the changed-subset counts and any
attribute override. `--claimed CATEGORY=N` compares an author's count with the
independently counted population (it records the difference; it does not fail the
run).

Exit codes: 0 clean and the population is non-empty; 1 defects; 2 prerequisite or
usage problem (stable `missing_prerequisite` code, for example `git_not_found`,
`git_too_old`, `shallow_clone`, `partial_clone`, `unresolved_revision`,
`no_merge_base`, `local_attributes_present`, `check_output_unparsed`,
`markdown_parser_missing`); 3 empty or
vacuous population (nothing was checked, so nothing is reported as verified).

What is checked:

- `md-links` covers every `*.md` file at head (or `--paths`), and reports the PR's
  changed files as a separate subset. It recognises inline links, images, reference
  links and definitions, autolinks and external-URL `<a href>` / `<img src>` tags
  (attribute values may contain `>`; closed comments are removed first); it
  does not claim to check "all links". File targets and images must exist in the head
  tree; `#fragment` anchors are checked against ATX and setext headings (GitHub slug
  rule, duplicates numbered; an image or tag in a heading adds no text, so
  `# ![Logo](l.png) Project` is `#-project`). A footnote definition (`[^1]: ...`) is read
  as ordinary text, so its links are checked. Undefined reference labels, empty destinations and links
  that leave the repository are defects. A link that differs from a tree path only by
  letter case is a warning, not a defect.
- `md-tables` finds GFM tables as the parser sees them, including tables inside lists
  and blockquotes. A header and delimiter row with different cell counts is reported
  as "not a table in GFM"; body rows with a different cell count than the header are
  flagged although GFM tolerates them. Cells are recounted from the source line, where
  an unescaped pipe splits a cell even inside a code span (as on GitHub). Pipe-separated
  text with no delimiter row is not treated as a table. Three shapes that render as
  plain text are reported as unsupported: a delimiter row inside an HTML block
  (`table_in_html_block`), one that starts a paragraph, for example after a blank line
  under the header (`orphan_delimiter_row`), and a line of only pipes, dashes, colons
  and spaces that is not a valid delimiter row (`malformed_delimiter_row`).
- `diff-check` runs `git diff --check` on `base...head` with attributes read from the
  head tree and `core.whitespace` pinned, so untracked `.gitattributes` and local or
  global git configuration cannot hide a defect. Attributes committed in the PR do
  apply, so a PR can switch off its own check (`-whitespace`, `conflict-marker-size`,
  `-diff`, macros); every such override is listed in the record as a warning together
  with whether the PR changed the attributes file. The population is the added text
  lines (renames are detected, so a pure rename adds none); an empty, deletion-only,
  binary-only or submodule/symlink-only diff is an empty population.

Limits: external URLs (any scheme of two or more characters, including `mailto:`; `C:/x` is a path) are counted but never
fetched, so they are not part of the validated population, and bare URLs in text are
not counted. Unsupported syntax is reported in the record and never counted as
validated: raw HTML links and images with a non-external value, HTML tables, Markdown
link syntax inside an HTML block (it is not rendered as a link), an inline link the
parser rejected (for example a space in the destination), a reference label that
contains markup or that is defined but not resolved by the parser, a line that looks
like a reference definition but is still text, fragments on non-Markdown, symlink or
submodule targets, an anchor that is missing from a file with raw HTML headings or
`id`/`name` anchors, code fences, HTML comments and `<pre>`/`<script>`/`<style>`/`<textarea>` blocks that
are never closed, nesting beyond the
parser limit (`nesting_limit_reached`), files over 200,000 bytes (`file_too_large`, never loaded,
because parse time grows with size) and files that are not UTF-8. A footnote's indented
continuation paragraph is parsed as indented code, so its links are not read: a file
with footnotes and an indented block containing `[` or `|` reports
`footnote_continuation_not_scanned` (once per file, from md-links and md-tables).
Listings are capped at 200 items per file and kind; a cap shortens the listing only:
`defect_count` stays exact, one `findings_truncated` warning summarises the rest, and
the exit status is unchanged. Code spans, code blocks, `<pre>` blocks and
HTML comments are never links. Prose such as `a[0][1]` is reported as an
undefined-reference defect (it is a reference link whose label is not defined). Not
detected: anything the parser itself handles differently from GitHub (the tool follows
markdown-it-py), a raw HTML link or image tag with unbalanced quotes or with more than
1,500 characters outside quoted values, an undefined reference whose text nests brackets
more than one level deep, and the exact line of a link inside a code span that wraps
lines. As in git, a Setext underline of exactly seven `=` is reported as a leftover
conflict marker. `diff-check` holds git's whitespace report in memory, so its memory use grows with
the number of whitespace errors in the PR.
Findings carry the block's start line plus the line breaks inside the paragraph, which
is exact for ordinary text. Git still reads
`.git/info/attributes` with the highest precedence and gives no way to turn it off, so
a non-empty file makes `diff-check` exit 2. A record is evidence of a run only if the
tool really ran: the digest is not a signature, and nothing in this change makes the
orchestration runtime execute these tools. Tests build synthetic git repositories in
temporary directories (fixed synthetic authors and dates, isolated git configuration),
assert record contents and populations, and fail when git is missing. The ledger
fields, report checker rules and role/skill changes that use these records are
described under "Claim ledger and report checker rules" above (issue #14, second change).
