# TASK_19 — Extract the selected-stream preview off the GUI thread

Prerequisite: TASK_18b and TASK_17c. Scope: `ui/viewer.py` (SourceViewer),
a small extraction worker if needed, relevant MainWindow invalidation hooks,
and its tests. No changes to codec, interval or player transport behaviour.

## Change

The selected-stream preview button submits a background extraction via
TASK_17c instead of calling it synchronously. Capture source identity,
stream, interval and a request generation. The worker receives only request
data + Event; attaching the player source and status messages remain GUI
operations. Keep at most one active extraction and one latest pending
request. Switching source/stream, whole-file playback, stop and session
replacement/close invalidate obsolete work and request cancellation. Check
current request and file identity before attaching a result. Discard stale
success or failure, delete only its owned preview output, and release the
player's previous owned preview before cleaning it up. Do not add a general
worker framework or redesign composition preview/still scheduling.

## Acceptance

- A deterministic delayed extraction test proves the GUI heartbeat works
  while extracting; switching streams/session cancels and does not attach
  the old result; the new request can complete. Assert obsolete owned output
  is removed and current output survives.
- Ordinary failure reports a useful status and does not substitute a
  different stream. Reuse the existing real audio/video extractor tests
  for stream selection and interval, and viewer tests for existing controls.
  These offscreen tests do not demonstrate perceptual playback quality.

Run only `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_source_preview_async.py tests/test_extractor.py tests/test_viewer.py`
(create the small named async test file) and lint changed Python files.
Global shutdown coordination is TASK_22–22c. Record and commit. This ends
the lean pilot: await reviewer feedback before TASK_20.
