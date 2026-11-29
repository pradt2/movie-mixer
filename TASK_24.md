# TASK_24 — Baseline core and render-plan scaling

Prerequisite: TASK_23b. Scope: diagnostics only; no product changes.

## Change

Create scripts/diagnostics/project_scaling.py with reproducible seeded two-hour projects of 1k, 5k and 10k clips, common synthetic assets, mixed rates and overlaps across tracks. Measure ID/point/interval queries, plan build, fingerprint and memory separately; report operation counts where easily available. Add simple independent linear reference queries in tests for later differential checks. Keep the benchmark reusable after later changes. Provide a simple --section selector for ids, queries, plan and audio-warnings (default all), preserving identical fixtures/settings.

## Acceptance

- Report per-size values, commands, environment/version and identified measured hot paths. Reference queries cover exact boundary/gap and track ordering on a small hand-checked fixture.
- Do not assert machine-dependent speed thresholds or implement optimisations.

Run `PYTHONPATH=src python scripts/diagnostics/project_scaling.py` and `PYTHONPATH=src python -m pytest -q tests/test_query_reference.py` (create it). Lint changed Python files; record baseline.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
