# TASK_28b-clear — Retire prepared entries safely during clear and close

Prerequisite: TASK_28b-cache. Scope: PreparedAudioCache lifecycle only.

## Change

Clear is nonblocking and makes old keys immediately unavailable.
Unleased completed entries may be removed; leased entries remain on disk
until their last release; a reservation made before clear must not
promote a result into the cleared store. Keep its capacity charged until
abort/end, and delete its partial only after the writer is finished.
A later key/reservation is independently owned (unique file path).
Close after the owning preview controller has joined; it rejects new
work and removes all unleased owned entries. Idempotent clear/close,
release/abort and unchanged user files. Do not adopt or sweep arbitrary
old temp directories; document abandoned directories after process kill
as a limit for later recovery work.

## Acceptance

- Deterministic interleaving (no spawned threads): acquire an entry,
  reserve another, clear, check both files still protected and lookup
  misses; old writer completion cannot register a hit; release/abort
  cleans those paths. A new reservation after clear is unaffected by
  old release. Close rejects work and leaves user sentinel intact.

Run only `PYTHONPATH=src python -m pytest -q tests/test_prepared_audio_cache.py` and lint changed Python. Commit and stop.
