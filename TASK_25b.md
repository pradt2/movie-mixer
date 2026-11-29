# TASK_25b — Index half-open timeline queries

Prerequisite: TASK_25. Scope: core interval lookup and measured callers.

## Change

Reuse snapshot-local view: sorted per-track nonoverlapping intervals with bisect for point/range queries. Preserve track order, top video, all active audio, muted/disabled behavior and exact fractional boundaries. Do not optimise render-plan sweep.

## Acceptance

- 100+ seeded small valid projects: compare point/range and winners against 24 linear reference, incl ties, gaps, empty ranges, mixed rates, disabled/muted and cross-track overlaps.
- Edit/relink/undo returns results for current immutable snapshot; compare 1k/5k/10k query scaling.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_core_model.py tests/test_timeline.py tests/test_query_index.py` and lint changed Python files. Run `PYTHONPATH=src python scripts/diagnostics/project_scaling.py --section queries` once.

Create the focused regression file(s) named above if absent: `tests/test_query_index.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
