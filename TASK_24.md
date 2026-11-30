# TASK_24 — Prepare repeatable scaling fixtures and query references

Prerequisite: TASK_23b. Scope: diagnostics and pure query tests only.

## Change

Create scripts/diagnostics/project_scaling.py with an importable seeded
fixture builder for 1k, 5k and 10k clips over two hours. Use a small shared
source catalogue, mixed rates, gaps, and overlaps only across tracks.
Construct valid immutable records directly rather than applying 10k edit
commands; generation/validation is not the timed workload. Reuse this
builder in later scaling tasks. No media generation, Qt or optimisation yet.

In tests/test_query_reference.py add simple independent linear reference
queries for track/clip/source ID, point winners/audio and interval hits.
Preserve observable ordering (including original clip order for
audio_clips_at and clips_in_interval), exact rational boundaries and
current missing/empty-range behaviour. Hand-check a small fixture; if a
semantic discrepancy is discovered, record it rather than silently changing
the production contract in this preparation task.

## Acceptance

- Fixture sizes, duration, valid nonoverlapping same-track clips and
  deterministic seed are checked (sort intervals once per track, not a
  quadratic validation audit), with no timing assertion.
- A small test compares current queries to the independent references at
  boundaries, gaps and overlapping tracks, with known expected results.

Run only `PYTHONPATH=src python -m pytest -q tests/test_query_reference.py` and lint changed Python. Create the named test file. Commit and stop; TASK_24-core adds timings.
