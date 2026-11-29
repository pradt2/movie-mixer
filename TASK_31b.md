# TASK_31b — Prove range-local cache reuse against decoded output

Prerequisite: TASK_31. Scope: small real range equivalence regression; no eviction/wiring.

## Change

For equivalent and changed keys from 31, render real short ranges using distinct sources, varied rate/fades and a distant edit. Verify equivalent range key implies identical decoded content, and relevant whole-clip context/identity changes cannot use old key. No new render strategy.

## Acceptance

- Decoded frame identities and PCM of same-key range agree before/after distant edit, with unused offline media excluded; affected range gets new key/refusal.
- Regression protects asset identity swaps with distinct material; no stale cache file treated as newly rendered.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_range_cache_equivalence.py tests/test_render_preview.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_range_cache_equivalence.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
