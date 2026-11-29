# TASK_31 — Fingerprint resolved content rather than the entire project

Prerequisite: TASK_30b. Scope: render/cache.py key only; no player/eviction wiring.

## Change

Canonical key includes resolved range, output settings, exact global frame/sample lattice, scale/geometry, renderer semantics version, relevant clip/source phase/preroll and whole-clip fade/tempo context, explicit asset ID plus recorded/checked identity pairs. Ignore labels/link IDs, selection, distant edits and unused assets only when provably irrelevant. Refuse changed/offline participating asset. Conservative full-snapshot fallback for uncertain cases.

## Acceptance

- Equal for genuinely distant edit, rename/link change and unused offline media. Changes or refusal for intersecting edits, stack/mute/rate/fade, geometry/output, boundary context, renderer version, identity and asset mapping; swap identities across IDs must differ.
- Use explicit key tests rather than snapshot-equality assumptions.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_render_cache.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
