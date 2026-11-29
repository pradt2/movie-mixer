# TASK_35b — Verify the documented continuous-integration commands

Prerequisite: TASK_35. Scope: verification only.

## Change

From current worktree with explicit PYTHONPATH=src and offscreen Qt, execute the exact local commands from 35 once. If available, record actual CI run, otherwise report unavailable. No unrelated production fixes.

## Acceptance

- Record tool versions, command status, elapsed time, test counts/skips; required cases must run, not silently skip. All named processes exit zero.
- Red relevant check is BLOCKED with evidence; no changes to expectations.

Run `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q`, `ruff check .`, `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/ab_workflow_check.py` and `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/shutdown_check.py` once.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
