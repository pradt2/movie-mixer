# TASK_20b — Gate composition stills by the current request

Prerequisite: TASK_20. Scope: StillController and MainWindow composition still request/result hooks.

## Change

Advance request identity on every request, including cache hit and no-source state. Invalidate on edit/relink, New/Open, mode switch and close. Gate image, failure and verified metadata by current identity; drop stale result even when its underlying snapshot compares equal. Use 20's mailbox, not another scheduler.

## Acceptance

- Delayed A then cached B: late success and failure from A do not replace B or its status.
- Parameterized invalidation for edit/relink, New/Open, mode/empty selection and close: old result ignored, current decode accepted.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_still_generation.py tests/test_framegrab.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_still_generation.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
