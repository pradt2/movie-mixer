# TASK_23b — Report truthful render progress in the window

Prerequisite: TASK_23. Scope: UI render progress/status only.

## Change

Use exporter outcome/progress contract from 23 in export and preview status. Completion is success only after publish; cancellation/failure visibly distinct. No extra progress calculation or backend changes.

## Acceptance

- Drive actual controller/UI callbacks with deterministic progress, cancellation, validation error and successful completion; status and progress agree with terminal outcome.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_export_gui.py tests/test_preview_gui.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
