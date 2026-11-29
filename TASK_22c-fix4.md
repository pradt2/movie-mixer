# TASK_22c-fix4 — Destroy the actual application window before Qt exits

Prerequisite: TASK_22c-fix3. Scope: ui/main_window.py::run_app quit tail and one regression in tests/test_gui_smoke.py.

## Change

The reviewer exercised run_app with a retained reference to its real MainWindow, scheduled a normal close using QTimer and observed exit code 0 but shiboken6.isValid(window) == True after run_app returned. Explicitly delivering DeferredDelete made it False. This is the same confirmed ordering defect as fix3, in production.

After the existing owner shutdown succeeds, schedule deletion and explicitly deliver the deferred-delete event on the GUI thread before leaving run_app. Preserve normal/deferred close, quit prompts, release order and process exit result. Do not force-delete if any owner is still live; if the existing watchdog/timeout path cannot safely complete, report a blocker rather than hiding it. Do not change worker contracts or introduce a generic lifecycle framework.

## Acceptance

- One short real-app regression schedules a normal close via QTimer, retains the MainWindow wrapper and calls run_app; it returns normally and the wrapper is invalid (C++ window destroyed) before QApplication teardown. Set isolated recovery/cache directories so no personal files or modal recovery interfere. Reuse the existing QApplication fixture if practical.
- Existing deferred-close/owner tests still pass and no window is deleted before owner release.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_gui_smoke.py tests/test_window_shutdown.py` and lint changed Python. Do not add a second application harness. Record concise evidence and commit.
