# TASK_29a — Preflight actual graph budget for each chunk

Prerequisite: TASK_29. Scope: exporter chunk preflight and command limits;
no join verification or codec changes.

## Change

Start with 29's frame-aligned candidate ranges. Fix the final piece set before deciding 28b1's reusable prefixes; do not prepare them for discarded candidates. Preflight direct-input candidate commands before starting preparation, then verify actual prepared-input commands before any composition encode. If the combined policy cannot be made safe within this scope, stop for reviewer direction. Check actual candidate plan
and built command (items, active inputs, filter graph bytes, total argv and
individual argument bytes) against existing limits or explicitly justified
conservative limits. Use the actual command builder and existing cancellable
measurement lookups, not a second graph estimator. For an over-budget
candidate, subdivide on an interior frame boundary and check the smaller
pieces; stop once a one-frame candidate cannot fit. A full-range command
that exceeds the budget must also take this path. Refuse an impossible
direct-input case before preparation; an actual prepared-command violation
must be detected before composition encoding and cleaned up, without
dropping streams. Reuse the accepted
ranges/commands; avoid unnecessary repeated probes/builds. Retain exact
coverage from 29 and existing owned file/cancellation semantics.

## Acceptance

- Use a small synthetic edit/dense-overlap fixture and low configured
  budgets to force additional subdivision. Assert actual accepted command
  sizes/counts and exact frame/sample coverage; at least one initially
  over-budget candidate becomes multiple accepted pieces.
- An impossible single-frame overlap or argument size is refused
  actionably before encoding/publishing. Assert that the composition encode runner
  was not called (and no preparation for an impossible direct-input
  case), not just that the final destination is absent.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_chunk_budget.py tests/test_render_exporter.py` and lint changed Python. Create tests/test_chunk_budget.py, reusing existing fake tools and plans. Actual decoded joins are TASK_29b. Record evidence and commit.
