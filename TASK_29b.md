# TASK_29b — Verify forced graph-budget chunk joins

Prerequisite: TASK_29a. Scope: real synthetic join regression; only fix partition bugs within 29/29a scope.

## Change

Force several chunks under 29a configured budgets. Use distinguishable pictures and PCM; measure decoded frame/sample identities at boundaries against single-pass output. Include retime, non-frame-aligned audio, crossing clips and a lossy input using verified 28 tolerance. Do not change graph or codec strategy.

## Acceptance

- Accepted pieces join without frame duplication/loss, extra audio priming or gaps; output sample/frame counts and join identities agree with single-pass within existing measured tolerance.
- Record actual process count. If failure requires graph/audio strategy changes, BLOCKED, do not loosen comparison.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_chunk_join.py tests/test_render_exporter.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_chunk_join.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
