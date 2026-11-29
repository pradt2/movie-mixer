# TASK_22b2 — Exercise window close against real owner wiring

Prerequisite: TASK_22b. Scope: focused Qt lifecycle tests; repairs only to 22b wiring.

## Change

Use deterministic fake jobs at the actual owner entry points, not replacement fake owners. Reuse job barriers from 22–22a7. Parameterize close during import, relink, selected extraction, still, step, composition preview, export verification and decorations; verify the actual MainWindow joins each owner. Do not retest isolated controller contracts.

## Acceptance

- Each job starts, close requests cancellation, release barrier gives successful window closure and owner stops; no old callback mutates UI and owned output is removed after release.
- At least one slow job defers close until released. No device-dependent playback claim.

Run only `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q tests/test_window_shutdown.py` and lint changed Python files.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
