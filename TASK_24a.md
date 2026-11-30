# TASK_24a — Baseline timeline paint and job latency

Prerequisite: TASK_24-core. Scope: diagnostics only; Qt timeline and worker observations.

## Change

Reuse 24's generated projects. Add a --ui mode to the benchmark: measure timeline paint and still/preview request response latency with offscreen Qt, plus memory. Use one fixed visible viewport, one still and one short preview per size, with existing synthetic media/desktop helpers where possible. Separate enqueue, actual paint and completion latency. Do not count an unexecuted request or fake decoder as actual completion. No optimisation.

## Acceptance

- Reproducible 1k/5k/10k table; real paint, still and short preview completion observed per size; clear synthetic/offscreen limits.

Implement and run `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/diagnostics/project_scaling.py --ui` once; lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
