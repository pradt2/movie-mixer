# TASK_32 — Give PreviewCache bounded pin-aware eviction

Prerequisite: TASK_31b. Scope: render/cache.py cache bookkeeping only.

## Change

Add explicit acquire/release for active and in-progress cache entries, bounded unpinned LRU. Never evict pinned/in-progress files; refuse budget overflow when every candidate pinned. Idempotent release/clear respects ownership and cannot remove user files. Keep existing clients compatible until 32b; no Qt changes.

## Acceptance

- Small budgets: pinned and in-progress entries survive competing allocations, refusal when all pinned, release makes entry evictable and bounds state.
- Non-cache sentinel survives clear/evict, duplicate release safe, failed allocation leaves no owned debris.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_render_cache.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
