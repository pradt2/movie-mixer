# TASK_28b-key — Define the identity of reusable processed clip audio

Prerequisite: TASK_28b1. Scope: prepared_audio.py pure key and tests; no cache.

## Change

Use a frozen value/tuple, not a new serialization or cryptographic scheme.
A reusable entry represents the complete processed clip. Include the Clip
and resolved StreamSource records (conservative extra fields are fine),
resolved asset path, recorded identity if supplied and checked actual
Identity (reuse fs.identity.check), output sample rate/canonical layout,
whole clip_samples and fade sample counts, and audio-processing semantics
version. Reject a missing/changed/unreadable asset; a record with no
recorded identity still needs actual identity at lookup/preparation.
Key creation never decodes media.

Exclude range-local start_sample/pre_samples/samples, picture geometry or
preset, other tracks/clips and document revision. Full clip processing
context is retained, not inferred from the requested range. Clip position
may conservatively invalidate. Do not reuse a partial job-local prefix
under a full-clip key. Use existing filesystem identity limitations.

## Acceptance

- One small parameterised key test: two different ranges of the same
  clip and an unrelated edit share a key; rate, source slice, gain/fade,
  output rate/layout, relink or actual identity change differ or refuse.
  A swapped asset identity cannot be accepted under the old key.
  No media encode.

Run only `PYTHONPATH=src python -m pytest -q tests/test_prepared_audio_cache.py` and lint changed Python. Create the focused file. Commit and stop.
