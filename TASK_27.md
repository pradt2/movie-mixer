# TASK_27 — Separate processed clip audio from range padding

Prerequisite: TASK_26b. Scope: render/graph.py audio construction only.

## Change

GraphBuilder._audio_item currently both processes a clip and places/pads
the result to full range length. Extract its existing processed and sliced
audio contribution (through atrim and timestamp rebase, before leading
silence/tail padding) into one private helper. Leave _audio_item and
build_audio with the same behaviour and graph order, including gain,
whole-clip tempo/fades, source reads and sample caps. Do not change the
mix strategy yet. This seam is reused in 27b and, if justified, 28b.

## Acceptance

- Existing graph and selected decoded audio timing tests pass unchanged in meaning;
  small graph test demonstrates a sliced contribution still has precisely
  the requested sample extent before placement. No graph/PCM semantics
  change and no new abstraction beyond the helper.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_render_graph.py tests/test_render_audio_timing.py::test_a_range_cut_inside_a_fade_continues_the_ramp tests/test_render_audio_timing.py::test_a_retimed_clip_across_a_chunk_boundary_stays_within_tolerance` and lint changed Python files. Record evidence and commit.
