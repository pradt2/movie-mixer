# TASK_28d — Bound excessive picture-range work or refuse honestly

Prerequisite: TASK_28c. Scope: picture-range preflight/decode path only.

## Change

If 28c shows all supported paths bounded, add a regression and leave product unchanged. Otherwise select a proven legal preceding frame and bounded preroll restoring existing global/clip phase; if sparse VFR/history cannot prove it, use explicit bounded slow fallback/refusal. Prefer refusal to speculative seeking. No storage or colour changes, no GUI-thread scan.

## Acceptance

- Real long-GOP and VFR cases match whole/short frame identity including clipped/tail bounds, or explicitly refuse unsupported costly request.
- Ordinary supported long-GOP progressive picture at a late film position yields a correct short preview and still; use 28c's existing long fixture (no full 4K encode). A refusal for this normal case is BLOCKED rather than completion. Keep a truthful refusal for genuinely unsupported/pathological cases.
- Measured processing/read extent proves far-end work bounded by stated policy; existing framegrab/identity checks unchanged.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_picture_range_bounds.py tests/test_framegrab.py tests/test_picture_identity.py` and lint changed Python files. Run `PYTHONPATH=src python scripts/diagnostics/picture_ranges.py` once.

Create the focused regression file(s) named above if absent: `tests/test_picture_range_bounds.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
