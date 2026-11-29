# TASK_24a — Baseline timeline paint and job latency

Prerequisite: TASK_24. Scope: diagnostics only; Qt timeline and worker observations.

## Change

Reuse 24's generated projects. Add a separate UI mode to the benchmark (or small adjacent script): measure timeline paint and still/preview request response latency with offscreen Qt, plus memory. Distinguish enqueue latency from actual decode/paint; report actual conditions. No optimisation.

## Acceptance

- Reproducible 1k/5k/10k table; at least one real paint and request completion observed; clear synthetic/offscreen limits.

Implement and run `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/diagnostics/project_scaling.py --ui` once; lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
