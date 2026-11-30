# TASK_27b — Assemble audio from range-local track streams

Prerequisite: TASK_27. Scope: graph.py build_audio and placement helpers only.

## Change

Group existing AudioItems by track, sorted by integer start_sample.
Reuse 27's processed/sliced contribution unchanged. Concatenate that
track's clip contributions with exact leading, interior and trailing
silence, rebasing timestamps as necessary; mix equal-span track streams.
Never concatenate clips from different tracks or round gaps in seconds.
Keep gain/tempo/fades, sample format/layout and clipping semantics; do not
touch chunk planning or pre-processing.

Before changing placement, capture decoded float PCM for one short varied
fixture using the current graph, with a stagger, gap, fade, cross-track
overlap, different input sample rate and retime. Keep the same fixture
for the comparison; temporary baseline data need not be committed.
Reuse existing tests/test_render_audio_timing.py helpers and arithmetic
checks, not a parallel renderer. If the new placement diverges, compare
against that baseline and existing tolerances; do not loosen acceptance.

## Acceptance

- That short fixture has the expected exact sample count and PCM agrees
  with pre-change output within existing documented tolerance; existing
  independent timing/fade assertions also pass.
- Graph check with dense clips proves final amix branch count follows
  active tracks, not clips. Compare actual branch count/time/memory
  using 24b's dense_audio baseline (no performance threshold).

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_render_graph.py tests/test_render_audio_timing.py` and lint changed Python files. Run `PYTHONPATH=src python scripts/diagnostics/dense_audio.py` once. Record baseline/comparison evidence and commit.
