# TASK_29 — Partition pieces by actual render graph budget

Prerequisite: TASK_28d. Scope: exporter _chunk_ranges and graph-budget preflight.

## Change

Choose piece cuts on global output frame boundaries using exact corresponding sample lattice. Verify actual candidate plan and command budgets (items, active inputs, graph and argv bytes) before accepting piece. Use existing configured limits or explicit justified conservative limits; no zero-frame pieces. Refuse overlap that cannot fit even one frame, never drop streams. Join behavior verification is 29b.

## Acceptance

- Synthetic 100+ edits, dense simultaneous tracks, crossing clips, fractional rates, short audio boundaries, zero-frame candidate and argv budget: every accepted piece fits all budgets and exact full index coverage.
- Impossible overlap or byte budget produces actionable refusal before rendering; record counts/limits.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_chunk_budget.py tests/test_render_exporter.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_chunk_budget.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
