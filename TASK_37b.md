# TASK_37b — Compare final scaling against the measured baseline

Prerequisite: TASK_37. Scope: verification and documentation only.

## Change

Run 24-core/24a/24b benchmark scripts using identical settings, 28 audio/picture and 30 sizing diagnostics once if those earlier final measurements are no longer representative. Compare growth/work/time/memory, note any regressions, processing limits, cache/disk refusal and remaining format limits. Reuse existing results (including the late-audio checks in 28b4) when unchanged. Label stale baseline hot-path descriptions as historical; keep identical fixture/settings and do not build another diagnostic harness. No optimisation here.

## Acceptance

- Table compares 1k/5k/10k and dense audio before/after with same fixtures/settings; other range/disk measurements linked to actual earlier evidence.
- README/architecture/progress accurately describe remaining storage, performance and format limits; no claim beyond measured evidence. Revisit the full-length 4K estimate from 30a against the user's agreed resource budget. Any known impossibility of normal late-film inspection, preview or full export blocks the real-film gate; request a narrowly scoped correction rather than expanding this measurement task.

Run `PYTHONPATH=src python scripts/diagnostics/project_scaling.py`, `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/diagnostics/project_scaling.py --ui` and `PYTHONPATH=src python scripts/diagnostics/dense_audio.py` once; only repeat other named diagnostics if relevant changed code invalidates earlier evidence (record why).

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
