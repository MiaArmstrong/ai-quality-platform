# Test Design

Decide what to test, how to derive cases, which layer proves each one, and what
not to add as durable automation. This standard covers selection and placement. Scenario format
lives in `given-when-then.md`, and refutation of a finished result lives in
`adversarial-verification.md`.

Never invent requirements to fill a plan. Ambiguous acceptance criteria are
questions for the work-item owner, not inputs to guess from.

## Risk-based prioritization

Score each behavior under test on two axes:

- **Impact**: money, data loss or corruption, security or privacy exposure,
  legal/compliance exposure, number of users affected, irreversible actions.
- **Likelihood**: new or heavily changed code, complexity, shared or
  concurrent state, many configuration paths, prior defect history.

| Tier | Content | Order |
|---|---|---|
| P1 | Critical paths whose failure is high-impact: the core flow, money, security, data integrity | Always planned; first to automate |
| P2 | Validation and negative paths, permissions, error handling, configuration paths | Planned next |
| P3 | Edge cases: unusual states, special input, concurrency, rare configurations | When risk justifies the cost |

Assign the tier from the impact x likelihood score. The Content column lists
typical examples, not rules. Authorization failures that expose another user's
or tenant's data are always P1.

Test-case priority is not defect severity or priority. For defects, use
`severity-vs-priority.md`.

Derive tier assignments from the acceptance criteria and the change itself, and
record the reason for each P1 assignment. If impact cannot be determined from
the available sources, say so and don't guess.

## Derivation techniques

Choose the techniques that match the shape of the behavior. One test per class
of risk, not one test per value.

- **Equivalence partitioning**: group inputs that should behave the same
  (valid, empty, wrong type, too long, malformed). Test one per class.
- **Boundary values**: for every limit, test min-1, min, max, and max+1
  (lengths, amounts, dates, counts, page sizes, rate limits, token limits).
- **State transitions**: for workflows, cover the valid transitions and prove
  that invalid ones are rejected (for example, cancelling an already-shipped
  order, or approving an already-rejected gate).
- **Decision tables**: when several conditions combine (role x plan x region,
  flag x permission), enumerate the combinations that change the outcome and
  drive them as data.
- **Authorization matrix**: each role x each sensitive action, including
  acting on another user's or tenant's resource. Verify that the denied role is
  denied, not only that the allowed role is allowed.
- **Configuration paths**: each behavior-changing setting is a partition. See
  AGENTS.md section 9.
- **Error guessing**: double submit, retry after a partial failure, expired
  session, concurrent edits, stale reads, Unicode and emoji, leading and
  trailing whitespace, very long input, markup or script in text fields.
- **AI behavior**: partition by intent class, in-scope vs. out-of-scope
  requests, context present vs. absent (groundedness), adversarial and
  prompt-injection inputs, and boundary conditions such as empty retrieval or
  context near the size limit. Evaluate against explicit criteria over a
  curated dataset, not a single sample (AGENTS.md section 12).

## Layer placement

Push each check to the cheapest layer that can prove it reliably.

| Check | Preferred layer |
|---|---|
| Field validation, business rules, error codes | API / service |
| Authorization | API / service, plus one UI check that the control is hidden or disabled |
| Data persisted correctly | Response validation plus authoritative read-back |
| User can complete the flow; UI wiring and navigation | A few high-value end-to-end tests |
| AI output quality | Evaluation dataset with explicit criteria and thresholds |
| Accessibility | Automated scan of key screens, plus keyboard and screen-reader checks on critical flows |
| Visual layout | Snapshot comparison on stable screens only |

If a UI test exists only to check ten validation messages, replace it with one
UI test and ten API cases.

## What not to add as durable automation

This section governs investment in the regression suite. It does not govern
the per-step execution classification. Whether an agent or a human executes a
step is decided by `qa-ticket-intake` step 9 (Automation candidacy). An
objective one-off check is still executed by the agent, even when it is not
worth keeping as a regression test.

- One-off checks with no regression value.
- UI that is still actively changing during design.
- Third-party systems the team does not own. Stub them at the boundary and test
  your own handling of their responses and failures.
- Behavior already well covered at a lower layer. Reference that coverage
  instead of duplicating it.
- Checks that `qa-ticket-intake` step 9 classifies as human. Use the criteria
  in that step (supplied as input when reviewing a plan); this standard does not
  define its own. A missing helper or
  fixture is not a reason to classify a check as human.

## Properties of a good test

- It has one reason to fail, and its name states that reason.
- It fails when the feature is broken in the most likely way. If you mutate the
  feature mentally (wrong value, nothing saved, error not shown, wrong user's
  data), the assertion catches it.
- Its starting state is explicit and differs from the expected end state (see
  "Default-state trap" in `adversarial-verification.md`).
- Arrange through fixtures, builders, or APIs; act through the behavior under
  test; assert the outcome, not the implementation.
- Where practical, it runs alone, in any order, in parallel, repeatedly, and
  against any supported environment, using unique data and cleanup that runs
  even on failure. Serialize shared-state tests explicitly when they cannot be
  isolated.

## Known product defects

Pin a product defect only after the failure has been classified PRODUCT
(AGENTS.md section 13) and a defect ticket exists. Pinning a TEST or UNKNOWN
failure as "today's behavior" turns a test bug into a green test.

When a classified product defect will not be fixed immediately, pin it with a
**characterization test**: a new test that asserts today's wrong behavior
explicitly, links the defect ticket, and whose failure message says that a
failure may mean the defect was fixed. Record the correct expected behavior in
the ticket and in that failure message. This is different from loosening the
original assertion until it passes: the characterization test names the defect
and asserts its exact current behavior. The characterization test replaces the
failing assertion for the life of the defect. This replacement is the only
sanctioned way to take a classified product defect out of the failing set. When the defect is fixed, replace the
characterization test with a regression guard for the correct behavior
(`definition-of-done.md`, Bug).

Do not use generic expected-failure markers: `unittest.expectedFailure`,
Playwright `test.fail()`, Jest `it.failing`, or `pytest.mark.xfail` without
`raises=` (strict or not). They pass on any failure, including a broken
fixture, locator, or import, so a broken test looks like a tracked defect. A
non-strict `xfail` also stays green after the defect is fixed.

Of these frameworks, only pytest can restrict an expected failure to one exception. If you use it,
set `strict=True` and `raises=` to the specific, narrowest exception the defect
produces; `raises=AssertionError` is still generic. In unittest, Playwright,
and Jest, use a characterization test instead.

Never weaken an assertion, raise a tolerance, add retries or sleeps, or skip a
test to make a product defect go green.

## Plan size

Start with a small, reliable set that covers every P1 behavior. A focused
suite that always gives a true signal is worth more than a broad one that
flakes. Record what was deliberately not covered and why.

## Provenance

The prioritization tiers, technique list, layer-placement table, test
properties, and known-defect guidance are adapted from the MIT-licensed
`nickeynikolovv/qa-automation-pro-skill` (commit `5a449fb`):
`skills/qa-automation-pro-skill/references/test-design.md`,
`skills/qa-automation-pro-skill/references/quality-gates.md`, and
`agents/qa-automation-reviewer.md`. They have been generalized beyond
Playwright and Jest, and AI-evaluation and governance content has been added.
The upstream copyright and permission notice is in `THIRD_PARTY_NOTICES.md`.
