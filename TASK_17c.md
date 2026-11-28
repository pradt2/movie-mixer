# TASK_17c — Cancel source-window extraction

Prerequisite: TASK_17b2. Scope: `media/extractor.py`, `tests/test_extractor.py`.
The synchronous viewer call remains TASK_19.

## Change

Give `extract_stream_window` an optional cancellation Event and run its
existing FFmpeg command through the shared runner, with the existing timeout
and bounded diagnostics (no need to retain stdout). Use a unique owned output
path for each extraction, including in a caller-supplied directory; only return
a completed preview. Clean up that request's partial output on cancellation
and failure, never a pre-existing file or caller-owned directory. Raise
`StreamPreviewCancelled` on cancellation for TASK_19; preserve the existing None return
on ordinary failure, with useful bounded diagnostics in the log. Keep the
selected stream, interval, codecs and 60-second window cap unchanged.

## Acceptance

- A ready test child writes a partial file and floods stderr before waiting
  silently: cancellation stops/reaps it, returns no preview and removes only
  that partial file. An ordinary unsuccessful child also leaves no partial
  output and returns None. A pre-existing file survives.
- Existing audio-only, video and missing-source extraction tests pass.

Run only `python -m pytest -q tests/test_extractor.py` and lint changed
Python files. No UI migration, new preview policy or cleanup of existing
viewer files in this task. Record and commit before TASK_18.
