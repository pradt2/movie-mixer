# TASK_36c — Handle discard and invalid recovery snapshots

Prerequisite: TASK_36b. Scope: recovery offer/discard and corrupt/missing snapshot.

## Change

Reuse 36 process harness to choose Discard and reopen saved baseline. Test unavailable/corrupt snapshot using isolated fixture and current recovery UI. Minimal fix only if directly necessary.

## Acceptance

- Discard restores baseline without repeated erroneous offer on next launch; original bytes unchanged.
- Missing/corrupt recovery is reported actionably and normal baseline remains available; no orphan subprocess.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_crash_recovery.py tests/test_project_save_gui.py tests/test_project_storage.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
