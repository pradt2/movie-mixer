# TASK_30 — Measure lossless staging size

Prerequisite: TASK_29b. Scope: diagnostics only; no estimator or exporter change.

## Change

Create scripts/diagnostics/staging_size.py. Measure a few short representative
synthetic FFV1/PCM outputs (about one or two seconds each) at 1080p/4K and differing channel counts. Use the
actual intermediate preset and report dimensions, frame/sample counts,
layout, measured file sizes, existing estimate_intermediate_bytes values
and assumptions. Include the measured prepared audio slice cost from 28b1,
if applicable. Keep one reusable fixture/invocation, no full-film encode
or claim of a compression-derived strict upper bound.

## Acceptance

- Reproducible table of actual bytes vs existing estimate, explicit
  assumptions/limitations, command and environment. Measurements are actual
  short encodes, extrapolation labelled separately. No product change.

Run `PYTHONPATH=src python scripts/diagnostics/staging_size.py` once and lint changed Python. Record evidence and commit.
