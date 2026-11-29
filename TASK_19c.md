# TASK_19c — Make the visible Source Viewer Stop button work

Prerequisite: TASK_19b. Scope: SourceViewer transport controls only.

## Change

Enable Stop while the selected-stream extraction is pending or playback is active, and use the existing stop/invalidation path. Restore correct control state when the operation ends. Do not redesign transport.

## Acceptance

- Use a deterministic delayed extraction; click the actual enabled Stop button and assert the cancellation token is set, late result is not attached, and owned output is removed.
- Click Stop during playback using existing viewer fixture; player stops, and no active action remains enabled incorrectly.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_source_preview_async.py tests/test_viewer.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
