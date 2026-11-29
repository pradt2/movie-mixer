# TASK_21 — Make composition preview completion session-safe

Prerequisite: TASK_20d. Scope: PreviewController and composition preview wiring.

## Change

Keep one active/latest pending render; capture session/request identity and current snapshot before submission; check before decode and acceptance. Invalidate on all edits, relink, New/Open, mode/no source and cache hit. Gate progress/errors and successful attachment/cache publication; delete only obsolete owned output. Range-local reuse is 32c.

## Acceptance

- Barrier delayed preview then edit/relink, replacement or cache hit: stale success/failure/progress cannot attach, pollute current cache or change status; superseded token is set.
- Correct latest result plays; owned obsolete output is removed, current output survives.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_preview_generation.py tests/test_render_preview.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_preview_generation.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
