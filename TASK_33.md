# TASK_33 — Extract composition preview request coordination

Prerequisite: TASK_32d. Scope: one behavior-preserving extraction from MainWindow.

## Change

Move only composition preview request/generation/result-acceptance bookkeeping into a small coordinator; retain widgets, player, still/source logic and signal wiring in MainWindow. Pass current snapshot provider and narrow callbacks. Move existing logic mechanically before any rename; no new service locator, common worker framework or alignment types.

## Acceptance

- Focused coordinator tests exercise current and stale request (success/failure), cache hit and session invalidation through fake callbacks; existing preview generation/pin regressions unchanged.
- Record moved responsibility and what stays in MainWindow; do not move further responsibilities.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_preview_coordinator.py tests/test_preview_generation.py tests/test_preview_pins.py tests/test_window_shutdown.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_preview_coordinator.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
