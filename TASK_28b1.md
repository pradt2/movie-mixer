# TASK_28b1 — Reuse prepared audio across chunks of one render job

Prerequisite: TASK_28b-read. Scope: exporter.py chunk path; no shared cache or UI.

## Change

Use the existing chunk candidate ranges and their replanned AudioItems.
For each clip appearing in multiple pieces prepare one prefix of length
max(pre_samples + samples) over those pieces, not necessarily the whole
clip. Reuse 28b/28b-read and pass the descriptor map to each piece. No
preparation for clips appearing just once or ordinary single-pass jobs.

Use the render job's owned paths and same cancellation token. Preflight
the exact additional PCM bytes with the existing check_temp_space estimate
and reserve before writing (one optional extra-byte argument is enough);
the fuller staging/disk policy remains TASK_30a/30b. Register every owned
partial/output before writing and remove on success, failure or cancel.
Keep existing source/destination checks, final validation and progress
contract. Capture the observed identity of a prepared source and compare
it at the final pre-publication check, even if no recorded identity was
supplied. Preparation must not emit job completion.

## Acceptance

- Extend test_audio_slice_reuse with one actual forced-chunk exporter job
  crossing a retimed lossy clip. Count actual preparation calls (once);
  assert exact sample count and decoded PCM equivalence to a contiguous
  reference using the same existing lossless intermediate preset (PCM16
  both paths; the prepared float precision itself was tested in 28b/read).
  Do not change chunk codecs to run this test. Record slice bytes,
  preparation count and elapsed time from this case. No --late rerun.
- Reuse a cancellation test: cancel after a prepared slice exists,
  assert owned pieces/slices gone, destination/source unchanged.
  An insufficient space case refuses before preparation.

Run only `PYTHONPATH=src python -m pytest -q tests/test_audio_slice_reuse.py tests/test_render_cancellation.py tests/test_render_exporter.py::test_chunked_render_refuses_when_the_disk_is_full` and lint changed Python. Commit and stop.
