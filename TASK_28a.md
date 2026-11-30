# TASK_28a — Measure late-range audio work

Prerequisite: TASK_28. Scope: diagnostic only, cost of processing from clip start.

## Change

Extend audio_ranges with a long synthetic source and short early/late ranges; measure decoded/processed extent, time and repeated processing for rates 1 and retimed cases, PCM and lossy. Distinguish codec seek cost from tempo state. Use short outputs, not full film encoding. Capture the actual decode commands and seek/read bounds as well as observable work (e.g. decoded samples or streamed progress). Command bounds and output size are not measurements of actual decoded extent; label the distinction and report if an extent cannot be observed. Recommend one bounded strategy based on evidence. Do not implement it.

## Acceptance

- Record actual early/late/repeated work and cost, with fixture, commands, format/rate and measured fidelity from 28. Identify where repeated work occurs; no speculative implementation.

Run `PYTHONPATH=src python scripts/diagnostics/audio_ranges.py --late` once; lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop the entire batch for reviewer direction before TASK_28b. No extra suites or checkpoint runs.
