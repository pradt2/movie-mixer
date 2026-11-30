# TASK_24-core — Measure core and render-plan scaling

Prerequisite: TASK_24. Scope: scripts/diagnostics/project_scaling.py only.

## Change

Use exactly 24's generated projects. Add the simple --section selector
(ids, queries, plan, audio-warnings; default all). Measure separately ID
lookups, point/range queries, plan building, audio-warning evaluation,
fingerprinting and memory. Use a fixed small workload of lookups/ranges
for all sizes; record operation counts where already easy to obtain.
Do not add production instrumentation, performance assertions or a
benchmark framework. Exclude fixture construction from timed sections.
Use actual existing functions, not approximations of them. For fingerprint
inputs, use small stable temporary files with known stat identity; no media
decode is required by this baseline.

## Acceptance

- One reproducible report with per-size measured values, fixed query workload,
  environment/settings, command and identified measured hot paths.
  Clearly distinguish process peak memory from per-section measurement.
  No optimisation or timing pass/fail threshold.

Run `PYTHONPATH=src python scripts/diagnostics/project_scaling.py` once and lint changed Python. Record baseline and commit.
