# TASK_26 — Sweep video boundaries instead of rescanning clips

Prerequisite: TASK_25b. Scope: render/plan.py video planning only.

## Change

Use sorted start/end events and active winner ordered by track priority. End before start at ties; preserve exact global frame lattice, zero-length quantised boundaries and contiguous item merging. Use one small brute-force test reference (reuse 24 query helpers), resolving winners on exact intervals and checking complete VideoItem fields on a few targeted/seeded small projects. Do not maintain a second production planner.

## Acceptance

- Seeded project differential compares full VideoItem sequence with independent brute-force plan, equal endpoints, gaps, stacked/disabled tracks, fractional rates and zero-frame ranges.
- Picture-identity regression unchanged; report plan scaling against 24, including operation counts if available.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_render_plan.py tests/test_picture_identity.py` and lint changed Python files. Run `PYTHONPATH=src python scripts/diagnostics/project_scaling.py --section plan` once.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
