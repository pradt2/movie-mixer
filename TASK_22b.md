# TASK_22b — Assemble nonblocking window shutdown

Prerequisite: TASK_22a7. Scope: MainWindow close path and session invalidation.

## Change

Use the recorded owner contracts. On first close request, invalidate session/generations, stop timers, reject new work, signal every owner before any join. If any owner has not stopped, defer close using a Qt timer and retry joins without pumping events or destroying objects. Repeated close is idempotent. After all stop, release players, then owned cache/files, then allow Qt teardown. New/Open invalidate and cancel obsolete jobs but do not permanently stop reusable owners.

## Acceptance

- With fake owner barriers, closing signals all owners before waiting; slow owner prevents window destruction and timer-driven retry eventually closes. Repeated close safe.
- Trace teardown: no late UI callback, no cache deletion before player release or owner join, no still-running owned worker destroyed. New/Open still permits fresh work.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_window_shutdown.py tests/test_document_session.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_window_shutdown.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
