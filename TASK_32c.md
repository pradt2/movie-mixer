# TASK_32c — Reuse composition previews after unaffected edits

Prerequisite: TASK_32b. Scope: composition preview invalidation and lookup.

## Change

Use 31 range keys at request and before attachment; keep 21 session/generation gate and 32 pins. Distant edits may reuse unchanged ranges; affected/relinked/unknown identity invalidates. Undo/redo still advances request generation. Do not touch still cache.

## Acceptance

- Distant edit/undo with equal range key reuses existing entry; overlap and relink cannot reuse old preview. Late old completion after cache hit never overrides newest or releases wrong pin.
- Check actual cache lookup/playback association, not just string equality.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_preview_generation.py tests/test_preview_pins.py tests/test_render_preview.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
