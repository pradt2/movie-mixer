# TASK_19d — Connect playback errors to the correct Qt signal

Prerequisite: TASK_19c. Scope: SourceViewer error handler only.

## Change

Use QMediaPlayer.errorOccurred (error and message), or a no-argument errorChanged handler that obtains the error from the player. Preserve useful backend failure status.

## Acceptance

- Deliver a player error via the actual connected Qt signal; assert useful visible status and no slot signature exception.
- A successful playback transition does not produce a failure status.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_viewer.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
