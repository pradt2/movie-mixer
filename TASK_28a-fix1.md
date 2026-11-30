# TASK_28a-fix1 — Keep audio summation order invariant across ranges

Prerequisite: TASK_28a (reviewed at fbbcf6b).
Scope: graph.py _track_streams, render/cache.py semantics version, one existing audio timing test file.

## Change

Reviewer reproduced this using the actual graph and FFmpeg 7.1.5: three
mono audio tracks a, b, c have staggered starts (0, 1/2, 1/4 s) and all
end at 3 s. The whole plan lists a,c,b; range [1,3) lists a,b,c.
_track_streams uses first-clip order, so the floating-point sum changes.
With constant PCM contributions +0.5, -0.5 and about 2^-26, all 96,000
overlapping float samples differed (0 vs 1.49e-8). This is small but violates
the exact join promise. Sort participating track IDs in one deterministic
order, independent of range-local clip order. Keep track concatenation and
all other processing unchanged. Advance the renderer semantics version
so old composed previews are not mistaken for the corrected render.

## Acceptance

- Add one small real three-track regression to test_render_audio_timing.py
  using its FLOAT_PCM/render_exact helpers. For example signed 16-bit
  constant sources 16384, -16384, 1 with gain 1/2048 on the last.
  Decode the same [1,3) interval of a whole render and independent range.
  Counts and every float sample agree exactly. Also assert that the
  actual generated audio input order is identical for the same active
  tracks in both ranges. This detects the old order even if a different
  FFmpeg build happens to sum without the observed rounding difference.
  Do not change CHUNK_JOIN_EXACT.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_render_audio_timing.py tests/test_render_graph.py tests/test_render_cache.py` and lint changed Python. Record and commit.
