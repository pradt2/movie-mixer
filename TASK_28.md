# TASK_28 — Measure PCM and lossy-source join fidelity

Prerequisite: TASK_27b. Scope: diagnostic only, audio joins.

## Change

Create scripts/diagnostics/audio_ranges.py and small independently checked varied synthetic signal fixture. Compare decoded output from single pass vs joined ranges at rates 1, 25/24 and 24/25 with a fade/boundary for PCM, AAC, AC3 input. Record sample counts, offsets/holes/priming, sample and RMS deviation; separate rate=1 codec effects from tempo-state effects. Do not change renderer or weaken PCM acceptance.

## Acceptance

- Reproducible table for codec/rate cases; positions independently known, sample counts and deviations reported. Report deviations against existing tolerances, separately for codec and tempo effects; propose any new tolerance for review rather than selecting one to make the measured cases pass. Red lossy comparison is diagnostic, not a pass of join correctness.

Run `PYTHONPATH=src python scripts/diagnostics/audio_ranges.py --joins` once and `PYTHONPATH=src python -m pytest -q tests/test_render_audio_timing.py::test_a_retimed_clip_across_a_chunk_boundary_stays_within_tolerance`; lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
