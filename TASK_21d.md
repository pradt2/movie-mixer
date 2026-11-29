# TASK_21d — Bound command-line media diagnostics

Prerequisite: TASK_21c. Scope: diagnostics.py and its direct tests only.

## Change

Replace outstanding unbounded diagnostics subprocess calls with the established runner/explicit bounded timeout. Keep version/availability output contract. Only expose cancellation if an existing caller has a token; no changes to GUI owners.

## Acceptance

- Missing executable, timeout and nonzero exit produce actionable diagnostic without hanging or unreaped child.
- Successful mock version probe preserves expected version/availability.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_diagnostics.py` and lint changed Python files.

Create the focused regression file(s) named above if absent: `tests/test_diagnostics.py`.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
