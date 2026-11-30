# TASK_29 — Put candidate chunk cuts on the global frame lattice

Prerequisite: TASK_28d. Scope: exporter _chunk_ranges only, not graph budgets.

## Change

Use the existing item-boundary heuristic to propose cuts, but make every
internal cut a global output-frame time. Reuse Quantisation's exact
ceil-frame/sample rules, retaining the requested outer range endpoints.
Discard duplicate/non-progressing cuts and pieces with zero output frames.
Do not use a separate floating-point audio clock. Keep the existing item
limit as a candidate heuristic only: actual graph-budget checking is 29a.

## Acceptance

- One hand-checked fractional-range case with a non-frame-aligned audio
  event and another with coincident/zero-frame candidate cuts. For each,
  replan the pieces: contiguous frame and sample index coverage exactly
  equals the whole plan, all pieces have frames, internal cuts are on the
  global frame grid.
- Existing chunk coverage and under-limit tests pass; name the new test(s)
  test_chunk_ranges_... so the focused selection includes them. Do not claim an
  actual command budget guarantee from candidate cuts.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_render_exporter.py -k "chunk_ranges or single_range_when_under_the_limit or audio_heavy_compositions_are_chunked"` and lint changed Python. Reuse existing chunk tests. Commit and stop.
