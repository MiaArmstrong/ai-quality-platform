# QA host invocation boundary

**Status:** working  
**Last reviewed:** 2026-09-25

Repository runtime checks apply after entry; they do not establish that a native
host invoked a requested skill. Existing direct-runtime tests cannot prove host
activation. Keep captured host traces separate from synthetic grader fixtures
and model-authored execution claims.

Provenance: [Issue 13](https://github.com/MiaArmstrong/ai-quality-platform/issues/13),
[investigation](../../docs/design/issue-13-investigation.md), and delegated
root-cause/architecture/adversarial review. Confidence high for the boundary;
deeper cause of the original host omission remains unknown. Proposed mitigation
received bounded design approval, not acceptance of implemented behavior.
The [capture milestone](../../docs/design/issue-13-capture-milestone.md) found
missing structured child evidence in the tested CLI stdout. Evaluator work is
stopped pending design review; independent capture review hit a usage limit.

Subsequent [app-server investigation](../../docs/design/issue-13-evidence-revision.md)
recovered linked child activity and actual command results through the documented
history API under the owning user profile. Sandbox-profile misses are not proof
of absent history. Assignment and exact return delivery remain unproven; retain
the evaluator gate. Do not substitute completion status for result receipt.

Canonical pointers: [Agent System](https://github.com/MiaArmstrong/ai-quality-platform/wiki/Agent-System)
and [Testing Strategy](https://github.com/MiaArmstrong/ai-quality-platform/wiki/Testing-Strategy).
As of 2026-09-25, these pages' execution-status descriptions lagged current
source (historical note; the staged copies under `docs/wiki-staging/` have since
been updated, and live Wiki publication state is unverified here). Publication
and synchronization remain part of the eventual approved change.
