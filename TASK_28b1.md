# TASK_28b1 — Reuse prepared audio across chunks of one render job

Prerequisite: TASK_28b. Scope: render/exporter.py chunk path and narrow graph
input wiring for prepared audio; no independent preview or cross-job cache.

## Change

If 28b took the no-change route, carry its evidence forward and finish
without unused plumbing. Otherwise prepare at most one contiguous processed
slice for each clip that would otherwise be processed repeatedly across
pieces. Keep paths in the render job's existing owned-file cleanup list
before writing, and the same cancellation token. Feed relevant exact
sample subranges from that slice into 27b's track assembly, without
reapplying clip processing. Normal single-pass rendering remains unchanged.
Record slice disk cost for TASK_30a; no new storage policy here.

## Acceptance

- One real forced-chunk case with a crossing retimed clip matches the
  contiguous reference from 28 in count, fade placement and measured
  tolerance. Assert actual preparation count (once for a reused clip)
  rather than only elapsed time. Use a lossy source case if supported
  by the measured 28 tolerance; unresolved fidelity is BLOCKED.
- Reuse existing cancellation fixture at preparation or later piece:
  owned slices and intermediates removed, original source/destination
  unchanged. Measure repeated work, disk and time against 28a.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_audio_slice_reuse.py tests/test_render_cancellation.py` and lint changed Python. Run `PYTHONPATH=src python scripts/diagnostics/audio_ranges.py --late` once after integration, not in the no-change case. Record evidence and commit.
