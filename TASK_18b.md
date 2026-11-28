# TASK_18b — Relink without blocking the window

Prerequisite: TASK_18. Scope: relink path in `ui/main_window.py`, a small
worker if needed, its tests, and existing relink test/script call sites.
No change to relink validation or document semantics.

## Change

The file chooser starts a background relink request, capturing the session,
asset, document snapshot and replacement path. Probe and prepare the existing
RelinkPlan on that worker using TASK_18's token. One active request per
window is enough; decline another while busy. On the GUI thread, reject a
completion if the request/session is no longer current, its captured
document no longer matches (a conservative retry is acceptable), or the
replacement no longer matches its probed identity. Only then apply the
existing RelinkDocumentCommand and existing UI refresh/refusal path.
New/Open/close invalidate the request and set its token; no stale success
or failure may mutate or prompt in a later session. A worker must not access
Qt widgets or require a blocked GUI callback to terminate. Do not add a
general task framework or refactor other controllers.

A relink request being accepted is not proof the relink succeeded. If the
private synchronous helper contract changes, adapt its existing test and
desktop-check callers to await the actual terminal outcome at the test/driver
boundary; no nested event-loop wait in production and no weakened assertions.

## Acceptance

- A single deterministic delayed-probe GUI test proves the event loop can
  process a heartbeat while pending; replacement of the session discards a
  late completion and signals cancellation. A stale document edit is refused.
- Existing real-fixture relink, rejection, whole-document undo and decoration
  invalidation checks still pass (await completion rather than submission).

Run only
`QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_relink_async.py tests/test_project_save_gui.py tests/test_ui_document_edits.py tests/test_ui_decoration_wiring.py tests/test_ui_source_safety.py -k 'relink or incompatible_replacement or saving_after_history_navigation'`
(create the small named async test file) and lint changed Python files.
Do not run the full desktop harness now; it is a checkpoint check. Worker
stop/join generalisation is TASK_22. Record and commit before TASK_19.
