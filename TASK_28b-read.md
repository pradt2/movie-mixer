# TASK_28b-read — Read prepared clip samples at exact byte offsets

Prerequisite: TASK_28b. Scope: prepared_audio.py, GraphBuilder and
build_job optional prepared-clip input mapping only.

## Change

When an AudioItem has a prepared descriptor for its own clip, replace
the source processing contribution with a raw float PCM input at
pre_samples * channels * 4 byte offset. One practical FFmpeg input:
-f f32le -ar <rate> -ch_layout <layout> -skip_initial_bytes <offset> -i <path>.
Reviewer verified this with a seekable stereo file using FFmpeg 7.1.5
(8-byte skip returned exactly the next pair of stereo samples).
Trim to item.samples and reset timestamps; use existing format/track
assembly. No second tempo/gain/fade/resample on prepared audio. Use integer byte offsets (including beyond 2 GiB). Check
descriptor rate/layout/count/size and slice bounds; refuse invalid
descriptors rather than silently padding corruption. Ordinary inputs
without a prepared descriptor retain existing processing.

Do not add a demuxer or Python streaming/PCM engine. No caller wiring yet.

## Acceptance

- Extend test_audio_slice_reuse with one real stereo fixture whose
  channels differ: choose a non-frame-aligned late sample index, cut
  through the actual prepared-input graph, compare floats/counts/channel
  order exactly with an independent slice of the reference. Check actual
  input offset and that no original audio source/tempo chain is used.
- Out-of-bounds/truncated descriptor is refused; ordinary audio path
  remains unchanged.

Run only `PYTHONPATH=src python -m pytest -q tests/test_audio_slice_reuse.py tests/test_render_graph.py` and lint changed Python. Commit and stop.
