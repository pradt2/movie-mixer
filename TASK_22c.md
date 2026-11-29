# TASK_22c — Prove repeated shutdown exits cleanly

Prerequisite: TASK_22b2. Scope: verification-only lifecycle checkpoint.

## Change

Create scripts/shutdown_check.py: at least 20 independent short subprocesses opening/editing/closing a synthetic project, covering active import/preview/still/render and other owners across iterations; per-process timeout, exit codes, logs and child-reap checks. Exercise actual window/owner code, not mock replacements. Run the existing long-project thread budget check once to settle the recorded 18 vs 16 failure. Full suite and lint once; optional actual desktop shutdown if available. No unrelated repairs; a red check stops the roadmap with reproducer/evidence.

## Acceptance

- Every subprocess exits zero, no timeout, leaked child, running-QThread destruction, bus error or segmentation fault; report individual exit codes.
- Long-project check passes its existing thread budget (do not raise limit). Full pytest exit zero without required skips; ruff clean. Record environment and what remains unverified.

Run `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/shutdown_check.py`, `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/long_project_check.py`, `PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q` and `ruff check .` once each. Record logs/exit status; if red, BLOCKED.

Follow AGENTS.md: record evidence for each acceptance item, defer unrelated findings, commit this task and stop.
