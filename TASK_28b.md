# TASK_28b — Reuse contiguous processed audio within one render job

Prerequisite: TASK_28a. Scope: render-job-owned audio slice processing, not cross-job cache.

## Change

Prefer one contiguous lossless processed clip slice reused across chunks, cut at exact integer output samples. Preserve global phase, gain and fade envelope. If 28a establishes no repeated processing, retain existing strategy with evidence. A new intermediate must be job-owned, cancel/cleanup correctly, with explicit disk cost; integrate stage sizing into 30 later. Do not implement independent preview optimisation here. If data does not justify a safe strategy, BLOCKED with a small reproducer rather than speculative rewrites.

## Acceptance

- Forced multiple ranges compare to 28 contiguous PCM/codec references: exact count/fade placement, no new gaps/priming, documented measured tolerance.
- Measure repeated processing count, disk/time versus 28a, and test cancellation removes owned temporary slice without touching source/destination.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_audio_slice_reuse.py tests/test_render_cancellation.py` and lint changed Python files. Run `PYTHONPATH=src python scripts/diagnostics/audio_ranges.py --late` once.

Create the focused regression file(s) named above if absent: `tests/test_audio_slice_reuse.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
