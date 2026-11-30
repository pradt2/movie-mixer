# TASK_28b2 — Reuse processed clips across independent preview renders

Prerequisite: TASK_28b-clear. Scope: exporter.py and prepare_preview
request wiring (render/preview.py); no Qt changes.

## Change

Add an optional prepared-audio store to RenderRequest and prepare_preview.
Only preview requests opting in use it; normal export remains job-local.
Resolve each participating clip key in the worker's render() after the
existing source checks. Acquire an existing complete clip with the same
key; on miss prepare and reserve a complete clip only if it avoids a
substantial late prefix (pre_samples >= 30 s of output audio AND at
least four times item.samples). This provisional policy is based on
the 28a prefix measurement, not a timing threshold. Early/short misses
use the existing demand-bounded direct path. If capacity is unavailable,
use the unchanged exact cancellable path, include the reason in the
existing render warnings, never approximate. Avoid treating ordinary fallbacks as a readiness pass if
they prove too slow at 28b4.

Use one acquired map for the render; feed it to single-pass and chunked
jobs, letting 28b1 prepare unresolved repeated clips job-locally. Release
leases in finally; abort partial on cancellation/failure. Check source
identity before preparing/using and after preparation, and keep existing
end-of-job source/destination validation (including checking the actual
identity captured for prepared data even if no recorded identity exists).
A successfully committed complete entry may survive a later render
failure; no partial entry may. An old or cleared reservation
must not attach to a newer request; valid committed audio is data only,
not a viewer result. Keep progress monotonic and cancellation responsive;
no new worker or persistent global cache.

## Acceptance

- Two actual separate late preview requests on a 120 s retimed lossy
  input with different ranges, same store, FLOAT_PCM reference: one
  full preparation, second reads the correct cached byte range with
  no original audio processing. Sample/count equality for both.
  Relevant edit or changed asset cannot hit; early miss does no
  preparation. Observe counts from actual helper/command invocation.
- A preparation cancellation or refused reservation leaves no partial
  entry or leaked lease; fallback does not claim a cache hit. A mid-job
  source identity change refuses publication, including with no recorded
  identity supplied.

Run only `PYTHONPATH=src python -m pytest -q tests/test_audio_slice_reuse.py tests/test_prepared_audio_cache.py tests/test_render_preview.py` and lint changed Python. No new long-workload diagnostic. Commit and stop.
