# TASK_30a — Account for staging, prepared audio and final-output capacity

Prerequisite: TASK_30. Scope: pure estimator in exporter.py and tests;
disk checks/publication are TASK_30b.

## Change

Extend the existing estimator using 30's measurements. Include exact
frame/sample counts, dimensions, actual layout, simultaneously owned
lossless pieces, job-owned prepared audio prefixes from 28b1, final output
and an explicit reserve. Distinguish staging and final-output budgets so
30b can combine them if on the same filesystem, without double-counting.
Label estimates that are not guaranteed bounds; do not assume compressed
bitrate guarantees or invent a hard bound from a few samples. Keep the
existing consumer compatible until 30b wires the new accounting.

## Acceptance

- Small pure tests check hand-calculated multichannel, 4K, slice, staging,
  final-output and reserve arithmetic, plus documented limits. Reuse
  existing estimate scaling test where possible.
- Calculate (do not encode) a representative edited 120-minute 4K project.
  Report peak temporary and final storage separately and compare against
  the available/agreed actual workstation budget. Report retained prepared
  preview-cache capacity/occupancy separately; existing files already
  reduce free space, while reservations for not-yet-written bytes count
  as additional demand. If no budget is known,
  state that explicitly; if the known normal mix cannot fit, mark BLOCKED
  and request a bounded-staging strategy decision. Do not claim ordinary
  refusal makes the intended workflow ready.

Run only `PYTHONPATH=src python -m pytest -q tests/test_disk_estimate.py tests/test_render_exporter.py::test_intermediate_estimate_scales_with_frames_and_geometry` and lint changed Python. Create tests/test_disk_estimate.py. Record calculations and commit; no repeat short encodes needed.
