# TASK_22c-fix8 — Isolate an exception during test-window release

Prerequisite: TASK_22c-verify2 (passed at 04e15b6).
Scope: tests/conftest.py and existing tests/test_gui_smoke.py only.

## Change

In _destroy_released_windows, the False-return branch keeps an unreleased
window alive, but an exception from a window's release (including its render
cancel/wait) aborts cleanup of every subsequent window. Handle ordinary
exceptions per window, retain the failed window and record its identity,
outstanding owners and exception type/message. Continue the existing cleanup
and explicit DeferredDelete delivery for successfully released windows.
Keep the session fixture's final failure report. Do not force-delete or
retry a failed window, suppress the failure, or change production shutdown.

## Acceptance

- Extend test_one_failed_release_is_reported_without_destroying_another_window
  to cover both False and a raised RuntimeError from _shutdown_preview,
  using the existing two real windows. In each case the other window's C++
  object is destroyed, the failed one remains valid, and the returned
  failure identifies it and its owners (and the exception when raised).
  Restore the injected failure and safely clean up the failed window.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_gui_smoke.py` and lint changed Python. Verify actual process exit, not merely pytest's summary. Record evidence; commit and stop. No full-suite or shutdown-matrix rerun.
