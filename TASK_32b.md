# TASK_32b — Pin composition preview through player lifetime

Prerequisite: TASK_32. Scope: composition preview cache/player wiring.

## Change

Use 32 pins at render ownership and playback attachment. Release previous pin only after player releases source, release pending pin on cancel/failure/obsolete completion, and close after owners joined. Do not yet change invalidation on edits.

## Acceptance

- Delayed render with competing eviction: in-progress output survives until completion; currently playing cache survives until release then evicts.
- Replacement, failed/cancelled request and close release appropriate pins in correct order; user files survive.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_preview_pins.py tests/test_window_shutdown.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_preview_pins.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
