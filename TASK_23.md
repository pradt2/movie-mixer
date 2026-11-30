# TASK_23 — Make render progress monotonic until publication

Prerequisite: TASK_22c-fix9. Scope: render/exporter.py progress accounting only.

## Change

Keep _run's progress local to one FFmpeg invocation (0..1); compose it at
the render-job boundary. In _render_chunked, weight each piece by its
actual frame/range length, not the entire remainder as _scaled_progress
currently does. A simple fixed staged policy: encoding all pieces occupies
0..0.45, the final join 0.45..0.90; a single-pass encode occupies 0..0.90.
Leave the remainder for checks/publication rather than pretending to measure
validation progress. Clamp and retain one high-water mark for the entire job.
Only emit 1.0 after successful verification, publication and cache commit
(if applicable). Completion of an encoder or the join is not job completion.
No graph or UI changes.

## Acceptance

- One small deterministic test drives unequal chunks, backward/duplicate
  progress and a successful join through the actual accounting path. Check
  intermediate weighted values against hand-calculated numbers, monotonicity,
  and that 1.0 appears only after publish. No progress line is also legal.
- Reuse a cancellation or final-verification failure test to assert progress
  remains below 1 and the destination is untouched; extend the existing real
  test_a_chunked_render_reports_exact_counts to assert final progress 1
  with its output assertions intact.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_render_exporter.py tests/test_render_cancellation.py tests/test_render_export.py::test_a_chunked_render_reports_exact_counts` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
