# TASK_24b — Baseline dense audio graph work

Prerequisite: TASK_24a. Scope: diagnostics only; short real FFmpeg render.

## Change

Use 100+ short clips, gaps and dense overlaps from shared generated fixtures; record graph input/branch count, command bytes, render time and memory without encoding a two-hour film. Preserve fixture and invocation for 27b. Late-range audio and disk measurements belong to 28a and 30 respectively, not here.

## Acceptance

- Record actual successful short render, sample count and measured baseline with repeatable command, FFmpeg version and settings. Distinguish measured quantities from extrapolation.

Create and run `PYTHONPATH=src python scripts/diagnostics/dense_audio.py` once; lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
