# TASK_37 — Run the final automated manual-editor gate

Prerequisite: TASK_36c. Scope: verification only; no feature or corrective implementation.

## Change

Run final full suite/ruff and unattended synthetic workflows exactly once. Reuse existing export, A/B, long-project and shutdown scripts; confirm proposal seam test and joins included by full suite, not separately. Record completed and failed checks with regression references, tools/platform, observed evidence. If a check fails, stop with narrow reproduction for reviewer; no changes to expectations.

## Acceptance

- All named checks return zero, required cases run, no crash or thread-budget failure. Capture actual process exit (including signals after the test summary), elapsed time, counts and skips; identify actual platform and GUI/offscreen evidence.
- Record remaining limitations and failed checks separately; no claim of real-film/perceptual verification.

Run `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q`, `ruff check .`, then `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/shutdown_check.py`, `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/ab_workflow_check.py`, `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/desktop_checks/export_check.py` and `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/long_project_check.py` once each (use actual display for desktop script if required; unavailable desktop must be reported, not counted green).

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
