# Private review material kept out of the repository

**Status:** working (hosted CI run of the guard not yet observed)

**Last reviewed:** 2026-11-30

## Observation

Private review material that was once untracked in the working tree of this public
repository has been moved outside the repository on the owner's instruction (issue #20, option
B). `.gitignore` carries a defensive `.portfolio-review/` entry, and
`tools/check_forbidden_paths.py` fails CI if any tracked path is under a
`.portfolio-review/` directory (any depth) or is an `.env`-style file other than
`.env.example` / `.env.template`.

## Source / evidence

Issue #20; `tools/check_forbidden_paths.py`; `tests/test_forbidden_paths.py`;
CI step "Forbidden tracked paths guard".

## Confidence

high

## Implications

`.gitignore` does not stop `git add -f`; the guard does. Do not recreate the
directory inside the repo. Do not put its contents in issues, PRs, or notes.

## Canonical documentation

README "CI contract"; docs/wiki-staging/Testing-Strategy.md
