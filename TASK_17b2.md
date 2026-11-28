# TASK_17b2 — Cancel waveform decoding

Prerequisite: TASK_17b. Scope: `media/waveform.py`, its call in
`ui/decorations.py`, and `tests/test_media_waveform.py`.

## Change

Migrate `audio_envelope` from its own Popen/read/stop loop onto the TASK_13
runner. Use the worker's stopping Event and the existing timeout. Use a
512 KiB strict stdout capture bound for the small astats metadata stream.
Parse only after successful exit, with both frame and peak lists capped by
MAX_BUCKETS. Keep the existing
window/bucket/rate checks and peak and timestamp interpretation. Map runner
cancellation to the shared `Cancelled` and other failures to `WaveformError`.
No partial envelope from a cancelled or failed child. Remove the obsolete
callback type if no longer used; keep the shared exception importable by
thumbnails and the worker.

No new audio analysis, sampling policy, queue, cache or session gate.

## Acceptance

- Adapt the existing cancellation tests to the Event API. One in-flight
  regression uses a ready test child that floods stderr and then stays
  silent; setting the Event cancels and reaps it within a bounded test wait.
- Existing real-media stream, silence/peak, bucket and duration tests pass.
- The existing background waveform test passes with the new Event call site.

Run only `QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_media_waveform.py tests/test_ui_decorations.py::test_a_waveform_arrives_from_the_background`
and lint changed Python files. No extra audio measurements or runner tests.
Record and commit before TASK_17c.
