# TASK_28a-fix2 — Distinguish optional diagnostic observations from failed renders

Prerequisite: TASK_28a-fix1.
Scope: scripts/diagnostics/dense_audio.py only.

## Change

TASK_27b recorded exit 1 because its /proc sampler missed every live
-filter_complex child. Both required product renders and their decoded
counts/progress passed, and actual built commands and aggregate child
high-water memory were available. The reviewer accepts those as required
measurement evidence, not a claim of per-encoder memory.

Make live child sampling optional telemetry; if a child was not observed,
print unavailable, not zero bytes/memory or "same argv". Retain actual
built graph counts/argv, elapsed time, published duration/sample/frame
and progress checks, and label RUSAGE_CHILDREN as largest waited-for
child over the run, not graph-specific. Do not enhance the sampler.
Conversely, a refusal of either required supported render must fail
the diagnostic (currently render_rows may only note a refusal).
Do not change the fixture/settings, product or validation tolerances.

## Acceptance

- Run the existing dense_audio.py once. Required real renders and checks
  pass, and the command exits 0 even if optional live-child data is
  unavailable. Identify the branch that handles missing observations and
  the branch where refusal/failed output is a failure. Report the existing
  before/after data compactly, not a revised benchmark suite.

Run only `PYTHONPATH=src python scripts/diagnostics/dense_audio.py` and lint changed Python. If a required result is missing/nonzero, BLOCKED. No rerun of earlier tasks.
