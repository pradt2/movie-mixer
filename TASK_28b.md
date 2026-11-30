# TASK_28b — Prepare one lossless processed audio clip for reuse

Prerequisite: TASK_28a. Scope: reusable clip-processing helper and its focused
real-media test; no exporter chunk-loop or independent-preview changes yet.

## Change

First use the measured result from 28a. If it establishes that processing
is already bounded and not repeated, record that evidence and finish with
no implementation. Otherwise, use 27's clip-processing seam to produce one
contiguous lossless processed clip slice on the output-sample axis.
Preserve the complete clip's existing resampling, tempo, gain and fade
context; do not rerun those operations on the resulting samples. Use
lossless float PCM (or a measured equivalent preserving the existing
numeric tolerance), a caller-provided job-owned path and the existing
cancellable process runner. Ordinary cut offsets are sample indices.

Do not introduce a slice cache, new mixer, lossy re-encode or a second
processing implementation. If existing processing cannot safely be reused,
or the measured joins show unresolved fidelity problems, record BLOCKED
with evidence and request reviewer direction instead of inventing another
algorithm.

## Acceptance

- For one short real retimed clip, decode the prepared slice and compare
  same-rate sample count, fade placement and measured samples with the
  contiguous reference from 28. A late subrange cut from the slice has
  the expected indices and samples. Reuse the existing diagnostic fixture;
  no exhaustive codec/rate matrix.
- Record actual slice bytes. A cancelled preparation does not publish a
  usable slice; it leaves no owned partial output, source untouched.
  Integration with the exporter job's ownership list is TASK_28b1.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_audio_slice_reuse.py` and lint changed Python. Create the named file if needed. If already bounded, record 28a evidence instead of creating an unused helper/test. Commit and stop.
