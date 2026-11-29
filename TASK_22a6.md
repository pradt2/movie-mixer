# TASK_22a6 — Give StreamPreviewController an explicit stop/join contract

Prerequisite: TASK_22a5. Scope: ui/preview_worker.py: StreamPreviewController and its own worker only.

## Change

Implement idempotent request_stop() (nonblocking, reject future work, cancel active and pending) and join(timeout_ms) -> bool, or adapt existing methods to those exact semantics. True means all owned workers/children actually stopped and reaped; timeout returns False and retains live objects. Joining must not depend on GUI event delivery; no processEvents loop or destruction of running QThread. Clear pending extraction, cancel active and clean owned stale output; preserve current player-owned file. Keep old public callers working until TASK_22b; record the concrete owner API in docs/progress.md. Do not change MainWindow close or other owners.

## Acceptance

- Barrier-controlled blocked worker: request_stop returns without waiting, new submission is rejected, active cancellation observed, short join reports False and worker remains owned.
- Release barrier: join returns True, no owned child/thread remains, repeated stop/join safe; accepted active/pending jobs have at most one terminal notification, with exactly one where the public API promises it.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_stream_preview_stop.py tests/test_source_preview_async.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_stream_preview_stop.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
