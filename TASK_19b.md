# TASK_19b — Reject an incomplete thumbnail decode

Prerequisite: TASK_19. Scope: media/thumbnails.py and its existing tests.

## Change

Correct the TASK_17b failure contract: a nonzero FFmpeg exit must not return a partly decoded strip as success, even if stdout contains complete frames. Keep cancellation distinct and successful strip ordering unchanged.

## Acceptance

- Fake runner returns at least one valid frame and nonzero exit: assert the documented failure outcome, no partial strip.
- Existing successful and cancelled decode tests still pass.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_media_thumbnails.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
