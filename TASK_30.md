# TASK_30 — Estimate lossless staging and reserve capacity

Prerequisite: TASK_29b. Scope: exporter estimate, measurements and pure tests.

## Change

Measure short representative synthetic FFV1/PCM outputs at 1080p/4K and different channel counts. Derive conservative estimate including dimensions, frame/sample counts/layout, active pieces, job-owned audio slices from 28b, final output and filesystem reserve. Label any estimate not a hard upper bound; never assume compressed bitrate guarantees. No streaming or full-film encode.

## Acceptance

- Table measured sizes vs estimate and explicit extrapolation assumptions. Pure tests show multichannel, 4K, final-output/staging and reserve accounting; documented underestimation limits.

Create and run `PYTHONPATH=src python scripts/diagnostics/staging_size.py` once; Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_disk_estimate.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_disk_estimate.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
