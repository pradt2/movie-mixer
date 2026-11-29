# TASK_20d — Gate source-step image and marking state

Prerequisite: TASK_20c. Scope: SourceStepController and SourceViewer source-step hooks.

## Change

Invalidate on new request, step supersession, source/stream selection, relink, New/Open, mode switch and close. Accept only latest image and actual verified PTS. While current PTS is unverified, Mark In/Out cannot use stale data. Preserve established marking semantics.

## Acceptance

- Delayed old steps (success and failure) cannot change visible image, status or PTS after each representative invalidation.
- Current step completes with verified PTS; actual Mark In/Out controls stay safe while pending and mark the visible frame on completion.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_source_step_generation.py tests/test_viewer.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_source_step_generation.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
