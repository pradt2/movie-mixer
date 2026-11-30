# TASK_28b-cache — Own and bound complete prepared audio entries

Prerequisite: TASK_28b-key. Scope: one small concrete PreparedAudioCache
in render/prepared_audio.py (or adjacent module) and file-based unit tests.

## Change

A private directory created for one window's lifetime; no adopted files
from previous runs, no generic cache framework. Store complete descriptor
entries by 28b-key. Provide acquire/release for read leases, reserve/commit/
abort for one writer. Each lease/reservation is tied to its exact entry
instance and has an idempotent release/abort; never release by key alone. The reserve owns a new unique partial path and exact
byte/count budget before decoding; commit verifies the expected complete sample count, format, size
and source identity, publishes only that reservation. Failure/abort removes
its own partial and releases budget. Use a lock around bookkeeping, not
around FFmpeg work. No separate worker or waiting for a busy key.

Bound bytes AND entry count (including reservations). Evict least-recently
used unleased complete entries before reserving; never delete leased or
in-progress files. Check actual free disk plus existing reserve margin.
Refuse if insufficient; no new write on refusal. Only remove files the
store created in its own directory. Set configurable limits, provisionally
16 GiB and 64 entries (one 120-min 48 kHz float32 stereo clip is about
2.58 GiB, 5.1 about 7.72 GiB; final user disk budget remains TASK_30a/37d).
Do not change PreviewCache (TASK_32 still owns composition preview files).

## Acceptance

- Small fake PCM files: reserve, commit, acquire/release, LRU eviction;
  a pinned entry survives competing requests, all-pinned or insufficient
  filesystem capacity refuses, abort frees reservation and partial file.
  A truncated/invalid commit cannot become a hit. User sentinel survives.
  Assert exact byte/count accounting, including in-progress entries.

Run only `PYTHONPATH=src python -m pytest -q tests/test_prepared_audio_cache.py` and lint changed Python. Reuse the same test file; no threads or actual encoding needed. Commit and stop.
