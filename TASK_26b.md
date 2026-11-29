# TASK_26b — Sweep audio warning breakpoints if measured useful

Prerequisite: TASK_26. Scope: render/plan.py _peak_level and warnings only.

## Change

Measure the audio-warning portion of 24 fixture. If not a demonstrated bottleneck, leave code unchanged and add comparison coverage. Otherwise sweep start/end and piecewise-linear fade/gain breakpoints, comparing both sides of discontinuities. Preserve existing warning semantics exactly, no graph changes.

## Acceptance

- Independent brute-force reference agrees on warning/peak decisions for overlaps, gain, fractional fades/rates, muted/disabled tracks and equal endpoints.
- Report measured before/after work; if no optimisation warranted, state why with data.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_render_plan.py` and lint changed Python files. Run `PYTHONPATH=src python scripts/diagnostics/project_scaling.py --section audio-warnings` once.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
