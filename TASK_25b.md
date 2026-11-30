# TASK_25b — Index half-open timeline queries

Prerequisite: TASK_25. Scope: core interval lookup and measured callers.

## Change

Reuse snapshot-local view: sorted per-track nonoverlapping intervals with bisect for point/range queries. Preserve top video, all active audio, muted/disabled behavior, exact fractional boundaries and existing tuple order (original clip order for audio_clips_at and clips_in_interval, sorted start for clips_on_track). Do not silently change empty-range behaviour identified by the 24 references. Do not optimise render-plan sweep.

## Acceptance

- One deterministic batch of seeded small valid projects (about 20–30, with targeted boundary cases): compare point/range and winners against 24 linear reference, incl ties, gaps, empty ranges, mixed rates, disabled/muted and cross-track overlaps.
- Edit/relink/undo returns results for current immutable snapshot; compare 1k/5k/10k query scaling.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_core_model.py tests/test_timeline.py tests/test_query_reference.py tests/test_query_index.py` and lint changed Python files. Run `PYTHONPATH=src python scripts/diagnostics/project_scaling.py --section queries` once.

Create the focused regression file(s) named above if absent: `tests/test_query_index.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
