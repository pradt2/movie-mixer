# TASK_32d — Reuse unchanged composition stills safely

Prerequisite: TASK_32c. Scope: composition still cache/invalidation only.

## Change

Derive conservative fingerprint of actual displayed output frame from resolved range mapping, including output settings and checked identity; use 31 key machinery when appropriate. Retain 20b generation gates, current identity check and bounded cache. Distant edits may preserve still; affected range or uncertainty invalidates. No source navigation change.

## Acceptance

- Distant edit/undo reuses current equivalent still without decode; overlap/relink changes key or refuses; cached B then late A cannot change current image/metadata.
- Cache remains bounded, no unverified frame accepted; existing real still-vs-render regression unchanged.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_still_generation.py tests/test_framegrab.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
