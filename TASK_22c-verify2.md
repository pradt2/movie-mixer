# TASK_22c-verify2 — Close the corrected lifecycle checkpoint

Prerequisite: TASK_22c-fix7. Scope: verification only, no fixes.

## Change

Re-run the existing four checkpoint commands once each on the clean tree after the focused corrections. Capture logs, real exit codes, versions, test counts/skips, and the resource comparison. Prior verification (14e1535) had 24/24 clean shutdown processes, 1223 passed and ruff clean; the fixed 16-thread criterion was the remaining red. It did not establish historical SIGSEGV causation, and the real window deletion was not verified then.

## Acceptance

- Existing shutdown script completes >=20 independent processes with zero crashes/hangs, live children or running-QThread destruction. Its delete mode verifies actual C++ window destruction. The separate exit mode is labelled accurately.
- Long-project script passes the corrected resource-growth check and all retained assertions. Full suite exits 0 without required skips and ruff is clean. The new real run_app and fixture regressions are included in the suite; no duplicate runs.
- If any process aborts/segfaults, keep the original log and actual signal. Capture faulthandler output and, if the platform has a core/debugger available, a native thread backtrace (e.g. coredumpctl debug and thread apply all bt); do not blindly repeat the full suite or claim exact native causation without evidence. A red check remains BLOCKED with a narrow reproducer for reviewer decision.

Run only:
- `PYTHONFAULTHANDLER=1 PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/shutdown_check.py`
- `PYTHONFAULTHANDLER=1 PYTHONPATH=src QT_QPA_PLATFORM=offscreen python scripts/long_project_check.py`
- `PYTHONFAULTHANDLER=1 PYTHONPATH=src QT_QPA_PLATFORM=offscreen python -m pytest -q`
- `ruff check .`

Record compact evidence and commit. If all checks pass, resume TASK_23; no claim of real-film/perceptual readiness.
