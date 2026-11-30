# TASK_25 — Index stable IDs within immutable snapshots

Prerequisite: TASK_24b. Scope: core/model.py and snapshot query tests.

## Change

Build a small snapshot-local mapping from track/clip/source IDs to existing records; reuse it for measured hot ID lookups, once per immutable snapshot. Keep error/missing behavior, structural equality and serialization unchanged; no external/global mutable cache. Leave interval lookup to 25b.

## Acceptance

- Compare ID lookup with independent linear reference for present/missing values; edit, relink and undo cannot return another snapshot's record.
- Repeat ID portion of 24 benchmark and record relative work/time.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_core_model.py tests/test_core_history.py tests/test_query_reference.py` and lint changed Python files. Run `PYTHONPATH=src python scripts/diagnostics/project_scaling.py --section ids` once.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
