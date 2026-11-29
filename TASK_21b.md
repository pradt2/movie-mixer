# TASK_21b — Make decoration requests and completions session-safe

Prerequisite: TASK_21. Scope: ui/decorations.py and timeline decoration wiring.

## Change

Coalesce obsolete thumbnail/waveform work: bound pending work by current requested visible keys, cancel stale active work, capture session/clip identity and asset/stream key. Validate on submit, completion and failure; invalidate on edits, relink, New/Open or no clip. No new cache semantics.

## Acceptance

- Delayed decoration for old session or changed clip/key after relink/track change cannot repopulate current cache or timeline; stale failure likewise ignored.
- Repeated requests and clear/replacement leave only current bounded pending work; cancelled worker sees token and latest valid result appears.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_ui_decorations.py tests/test_ui_decoration_wiring.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
