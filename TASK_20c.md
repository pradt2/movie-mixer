# TASK_20c — Synchronise source-step requests

Prerequisite: TASK_20b. Scope: SourceStepWorker mailbox and accumulation in ui/render_worker.py.

## Change

Apply the same atomic take/publish principle independently to source steps. Keep bounded pending state, preserve accumulated step intent for rapid same-source stepping and actual decoded PTS navigation. Cancel superseded source/window work. Do not change source frame selection or introduce a common worker framework.

## Acceptance

- Barrier take/replace test proves newest intent survives and superseded active work is cancelled.
- Rapid same-source forward/back requests land on the same actual frame as the equivalent legal sequential navigation; new source does not inherit old step count.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_source_step_mailbox.py tests/test_frame_index.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_source_step_mailbox.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
