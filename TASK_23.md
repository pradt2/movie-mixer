# TASK_23 — Make render progress monotonic until publication

Prerequisite: TASK_22c-verify2 (green). Scope: exporter progress accounting only.

## Change

Normalize progress by work/range length across pieces and join/verification; clamp and retain high-water mark. Only successful final verification and publication may emit 1.0. Missing, duplicate and backward input, failure or cancellation must not imply completion. No graph changes.

## Acceptance

- Fake progress sequence with unequal pieces, missing/duplicate/backward timestamps, join and validation: values in [0,1], nondecreasing, correctly weighted, no 1 before publication.
- Failure/cancellation before publication never reaches 1; successful real forced-chunk render ends at 1.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_render_exporter.py tests/test_render_cancellation.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
