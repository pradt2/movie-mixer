# TASK_36b — Recover unsaved import and relink transactions

Prerequisite: TASK_36. Scope: reuse real-crash subprocess harness.

## Change

Extend 36 harness with import-only and relink changes separately, preserving TASK_10 document semantics. Reopen and restore through actual recovery path. No storage refactor.

## Acceptance

- Both cases restore exact unsaved asset mapping/document state, baseline bytes untouched; clean child termination and original media intact.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_crash_recovery.py tests/test_project_relink.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
