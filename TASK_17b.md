# TASK_17b — Cancel thumbnail decoding

Prerequisite: TASK_17. Scope: `media/thumbnails.py`, the thumbnail call in
`ui/decorations.py`, and `tests/test_media_thumbnails.py`.

## Change

Replace the private Popen/read/stop loop in `video_strip` with the existing
`media.process.run_process`. Accept a cancellation Event and pass the
decoration worker's existing stopping Event (not its bound method).
Use the existing timeout and MAX_BYTES as a strict capture limit; keep the
existing frame-count/size guards and JPEG parsing. Drop the old CancelCheck import; the waveform API remains unchanged until TASK_17b2. Do not return a strip from
a cancelled, failed or overflowing child. Translate cancellation to the
existing `Cancelled` and other runner failures to `ThumbnailError` with
bounded diagnostics. Preserve grid, stream choice, dimensions and payload.

Waveform migration is TASK_17b2; supersession, queue and result ownership are
TASK_21; joining workers is TASK_22. Do not change any of those here.

## Acceptance

- One regression drives the thumbnail adapter with a test child which emits
  more than a pipe of stderr, then waits silently. Set the Event once the
  child is ready; the adapter raises Cancelled and the child is reaped.
  Use a bounded test wait so the old defect fails rather than hangs.
- Existing measured colour/grid tests pass; adapt the existing immediate
  cancellation test to the Event API without weakening its assertion.

Run only `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_media_thumbnails.py tests/test_ui_decorations.py::test_thumbnails_arrive_from_the_background`
and lint changed Python files as in AGENTS.md. No new runner tests.
Record the result and commit before TASK_17b2.
