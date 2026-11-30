# TASK_28b — Prepare a seekable, lossless processed audio prefix

Prerequisite: TASK_28a-fix2.
Scope: render/graph.py clip-processing seam, small render/prepared_audio.py
helper and focused tests. No chunk loop, cache or UI.

## Reviewer decision

28/28a show sample-exact joins when the same clip-wide processing is
recomputed, but range-local source seeking breaks lossy/retimed audio.
Prepare the same stream once, then read its already-processed samples.
Do not approximate or change the codec/tempo phase. Preserve the existing
whole-clip context even if only a prefix is needed.

## Change

Use GraphBuilder._processed_clip_audio with range position/pre_samples
zero and a requested prefix length N (0 < N <= clip_samples). Reuse
its existing source cap, resampling, layout, tempo, gain and whole-clip
fade counts, and final cut at N. Create one audio-only FFmpeg job using
the existing cancellable runner, with its deadline based on prepared
audio duration rather than the short requested preview; no video or
second DSP chain.

Use interleaved little-endian float32 PCM (f32le), with no container
header. A small immutable descriptor records owned path, sample count
per channel, output sample rate, canonical layout and channel count.
The expected size is exactly N * channels * 4 bytes. Derive channel
count for the supported layouts; never silently downmix. Write to an
explicit caller-owned partial path; return a usable descriptor only
after successful process exit, exact size, cancellation and source
identity checks. Clean failed partial files; do not overwrite arbitrary
existing paths. Caller preflights capacity (28b1 and 28b-cache).

## Acceptance

- One real retimed lossy input with a fade and nonzero source start:
  prepared prefix (including part of the fade) equals the corresponding
  decoded FLOAT_PCM contiguous reference sample for sample and in count;
  exact expected byte count. Reuse tests/test_render_audio_timing.py's
  fixtures/helpers, not audio_ranges.py's measurement machinery.
- Cancel preparation using an existing controlled-runner fixture:
  no usable descriptor/partial file, source unchanged.

Run only `PYTHONPATH=src python -m pytest -q tests/test_audio_slice_reuse.py` and lint changed Python. Create the focused file. Commit and stop.
