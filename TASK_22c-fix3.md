# TASK_22c-fix3 — Actually destroy released test windows before QApplication

Prerequisite: TASK_22c-verify (commit 14e1535; checkpoint remains BLOCKED).
Scope: tests/conftest.py and a focused existing GUI smoke test; no product changes.

## Change

Reviewer reproduced the old missing-fake-interface failure on 7ed1e76 (15 teardown errors, live decoration QThread, exit 134). The harness-only fix 19f79f6 made the same 15 tests exit 0. Keep that fix.

A separate defect remains: deleteLater() followed by five processEvents() calls does not deliver DeferredDelete outside an event loop. Reviewer confirmed this with PySide6 6.12 and real MainWindow instances; shiboken6.isValid stayed True until QCoreApplication.sendPostedEvents(receiver, QEvent.Type.DeferredDelete) was called. See https://doc.qt.io/qt-6/qcoreapplication.html#processEvents.

Make the session fixture actually destroy each successfully released window on the GUI thread while QApplication lives. Explicitly deliver its deferred deletion (or use an equivalent verified existing Qt mechanism). Use one small callable cleanup helper if needed to test the existing fixture, not a new harness. Do not schedule deletion for a window whose shutdown returns False or raises. Finish cleanup of other windows before reporting the failure; keep failed windows owned and report their identities/owners. Never force-delete a live worker.

## Acceptance

- One small regression calls the actual cleanup path on multiple real MainWindows; after successful owner shutdown the C++ objects are invalid (shiboken6.isValid is False or destroyed signal observed), not merely hidden. Fails with the original processEvents-only deletion.
- One failed release does not prevent destruction of the other released window; the failed window remains valid and the failure is reported. Restore the injected failure and safely release it in test cleanup.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_gui_smoke.py tests/test_import_session_isolation.py` and lint changed Python. Reuse existing fixtures. Record concise evidence and commit.
