# TASK_36 — Recover unsaved changes after actual process kill

Prerequisite: TASK_35b. Scope: synthetic subprocess recovery test; minimal in-scope fix only.

## Change

Create tests/test_crash_recovery.py with child window in isolated temp project/cache. Save baseline, make unsaved edit, wait for actual timer/path recovery snapshot (explicit readiness marker, timeout and captured logs), SIGKILL child, reopen second process and choose Restore via actual UI. Use a cleanup finally block for children. No graceful close as substitute.

## Acceptance

- Restore recovered unsaved clip edit exactly; original saved file bytes unchanged and not mistaken for recovery; killed child and second process reaped.
- Report actual exit status including expected SIGKILL; any timer/offer failure beyond narrow scope is BLOCKED.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_crash_recovery.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
